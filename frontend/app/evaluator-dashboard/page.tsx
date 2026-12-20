"use client";

import { useEffect, useState, useCallback, useMemo } from "react";
import { useRouter } from "next/navigation";
import api from "@/lib/api";
import {
  Loader2,
  Users,
  FileText,
  CheckCircle,
  Clock,
  AlertTriangle,
  Edit3,
  Eye,
  Search,
  Plus,
  Download,
  MessageSquare,
  History,
  BarChart3,
  BookOpen,
  ClipboardCheck,
  Columns,
  ChevronLeft,
  ChevronRight,
  RotateCcw,
  ShieldCheck,
  X,
} from "lucide-react";
import DuplicateCompareModal from "@/components/DuplicateCompareModal";
import DocumentPreviewModal from "@/components/DocumentPreviewModal";
import { AssignmentsManagementView } from "@/components/AssignmentsManagementView";
import { CreateAssignmentModal } from "@/components/CreateAssignmentModal";
import Charts from "@/components/Charts";

type EvaluatorTab =
  | "overview"
  | "assignments"
  | "submitted"
  | "evaluation"
  | "feedback"
  | "analytics";

interface SummaryData {
  total: number;
  pending: number;
  evaluated: number;
  resubmission_requested: number;
  flagged: number;
  failed_or_pending_analysis: number;
  severity_distribution: Record<string, number>;
  assignments: { id: number; title: string }[];
}

const DEFAULT_SUMMARY: SummaryData = {
  total: 0,
  pending: 0,
  evaluated: 0,
  resubmission_requested: 0,
  flagged: 0,
  failed_or_pending_analysis: 0,
  severity_distribution: {},
  assignments: [],
};

export default function EvaluatorDashboard() {
  const router = useRouter();
  const [token, setToken] = useState<string>("");
  const [loading, setLoading] = useState(true);
  const [tableLoading, setTableLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [assignedSections, setAssignedSections] = useState<any[]>([]);
  const [allAuthorizedSubs, setAllAuthorizedSubs] = useState<any[]>([]);
  const [items, setItems] = useState<any[]>([]);
  const [summary, setSummary] = useState<SummaryData>(DEFAULT_SUMMARY);
  const [totalItems, setTotalItems] = useState(0);
  const [totalPages, setTotalPages] = useState(1);

  const [activeTab, setActiveTab] = useState<EvaluatorTab>("evaluation");
  const [isCreateModalOpen, setIsCreateModalOpen] = useState(false);
  const [refreshAssignmentsTrigger, setRefreshAssignmentsTrigger] = useState(0);

  // Filters, sorting, pagination (backend-driven)
  const [searchQuery, setSearchQuery] = useState("");
  const [debouncedSearch, setDebouncedSearch] = useState("");
  const [filterSection, setFilterSection] = useState("");
  const [filterAssignmentId, setFilterAssignmentId] = useState("");
  const [filterSubStatus, setFilterSubStatus] = useState("");
  const [filterPlagStatus, setFilterPlagStatus] = useState("");
  const [filterEvalStatus, setFilterEvalStatus] = useState("pending");
  const [dateFrom, setDateFrom] = useState("");
  const [dateTo, setDateTo] = useState("");
  const [sortBy, setSortBy] = useState("pending_first");
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(15);

  // Modals
  const [compareState, setCompareState] = useState<{
    uploadId: number;
    initialView: "analytics" | "split";
  } | null>(null);
  const [previewUpload, setPreviewUpload] = useState<any>(null);
  const [feedbackViewUpload, setFeedbackViewUpload] = useState<any>(null);
  const [historyData, setHistoryData] = useState<{
    student_name: string;
    assignment_id: number | null;
    versions: any[];
  } | null>(null);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState<string | null>(null);

  // Evaluation form modal state
  const [gradingUpload, setGradingUpload] = useState<any>(null);
  const [marks, setMarks] = useState<string>("");
  const [maxMarks, setMaxMarks] = useState<number>(100);
  const [evalStatus, setEvalStatus] = useState<string>("Evaluation Completed");
  const [decision, setDecision] = useState<string>("Cleared");
  const [comments, setComments] = useState<string>("");
  const [savingEval, setSavingEval] = useState(false);
  const [evalSuccess, setEvalSuccess] = useState("");
  const [evalError, setEvalError] = useState("");

  // Debounce search input
  useEffect(() => {
    const t = setTimeout(() => {
      setDebouncedSearch(searchQuery);
      setPage(1);
    }, 300);
    return () => clearTimeout(t);
  }, [searchQuery]);

  // Adjust sensible defaults when switching between Evaluation and Submitted Assignments tabs
  const switchTab = (tab: EvaluatorTab) => {
    setActiveTab(tab);
    setPage(1);
    if (tab === "evaluation") {
      setFilterEvalStatus("pending");
      setSortBy("pending_first");
    } else if (tab === "submitted") {
      setFilterEvalStatus("");
      setSortBy("newest");
    }
  };

  // Load sections + full overview snapshot (for Overview, Feedback, Analytics tabs)
  const fetchOverview = useCallback(async () => {
    try {
      setLoadError(null);
      const [secRes, allRes] = await Promise.all([
        api.get("/evaluator/sections"),
        api.get("/evaluator/submissions"),
      ]);
      setAssignedSections(Array.isArray(secRes.data) ? secRes.data : []);
      setAllAuthorizedSubs(Array.isArray(allRes.data) ? allRes.data : []);
    } catch (err: any) {
      if (err.response?.status === 401) {
        router.push("/login");
      } else if (err.response?.status === 403) {
        router.push("/user-dashboard");
      } else {
        setLoadError(err.response?.data?.detail || "Failed to load evaluator workspace.");
      }
    } finally {
      setLoading(false);
    }
  }, [router]);

  // Backend-driven filtered + sorted + paginated submissions query
  const fetchSubmissionsPage = useCallback(async () => {
    try {
      setTableLoading(true);
      setLoadError(null);
      const params: Record<string, any> = {
        paginated: true,
        page,
        page_size: pageSize,
        sort_by: sortBy,
      };
      if (debouncedSearch.trim()) params.search = debouncedSearch.trim();
      if (filterSection) params.section = filterSection;
      if (filterAssignmentId) params.assignment_id = Number(filterAssignmentId);
      if (filterSubStatus) params.submission_status = filterSubStatus;
      if (filterPlagStatus) params.plagiarism_status = filterPlagStatus;
      if (filterEvalStatus) params.evaluation_status = filterEvalStatus;
      if (dateFrom) params.date_from = dateFrom;
      if (dateTo) params.date_to = dateTo;

      const res = await api.get("/evaluator/submissions", { params });
      const payload = res.data || {};
      setItems(Array.isArray(payload.items) ? payload.items : []);
      setTotalItems(payload.total ?? 0);
      setTotalPages(payload.total_pages ?? 1);
      if (payload.summary) setSummary(payload.summary);
    } catch (err: any) {
      if (err.response?.status === 401) {
        router.push("/login");
      } else {
        setLoadError(err.response?.data?.detail || "Failed to query submissions.");
      }
    } finally {
      setTableLoading(false);
    }
  }, [
    router,
    page,
    pageSize,
    sortBy,
    debouncedSearch,
    filterSection,
    filterAssignmentId,
    filterSubStatus,
    filterPlagStatus,
    filterEvalStatus,
    dateFrom,
    dateTo,
  ]);

  const refreshAll = useCallback(async () => {
    setRefreshAssignmentsTrigger((prev) => prev + 1);
    await Promise.all([fetchOverview(), fetchSubmissionsPage()]);
  }, [fetchOverview, fetchSubmissionsPage]);

  useEffect(() => {
    const storedToken = localStorage.getItem("token");
    const role = localStorage.getItem("role");
    if (!storedToken) {
      router.push("/login");
    } else if (role !== "evaluator" && role !== "admin") {
      router.push("/user-dashboard");
    } else {
      setToken(storedToken);
      fetchOverview();
    }
  }, [router, fetchOverview]);

  useEffect(() => {
    if (token) {
      fetchSubmissionsPage();
    }
  }, [token, fetchSubmissionsPage]);

  const resetFilters = () => {
    setSearchQuery("");
    setDebouncedSearch("");
    setFilterSection("");
    setFilterAssignmentId("");
    setFilterSubStatus("");
    setFilterPlagStatus("");
    setFilterEvalStatus(activeTab === "evaluation" ? "pending" : "");
    setDateFrom("");
    setDateTo("");
    setSortBy(activeTab === "evaluation" ? "pending_first" : "newest");
    setPage(1);
  };

  const handleDownload = async (sub: any) => {
    try {
      const res = await api.get(`/admin/download/${sub.id}`, { responseType: "blob" });
      const url = URL.createObjectURL(new Blob([res.data]));
      const link = document.createElement("a");
      link.href = url;
      link.setAttribute("download", sub.file_name || "submission");
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (err: any) {
      alert(err.response?.data?.detail || "Failed to download file.");
    }
  };

  const openHistoryModal = async (sub: any) => {
    setHistoryError(null);
    setHistoryData(null);
    setHistoryLoading(true);
    try {
      const res = await api.get(`/evaluator/submissions/${sub.id}/history`);
      setHistoryData(res.data);
    } catch (err: any) {
      setHistoryError(err.response?.data?.detail || "Failed to load submission history.");
    } finally {
      setHistoryLoading(false);
    }
  };

  const openGradingModal = async (sub: any) => {
    setGradingUpload(sub);
    setMarks(sub.marks !== null && sub.marks !== undefined ? String(sub.marks) : "");
    setMaxMarks(Number(sub.max_marks || 100));
    setEvalStatus(
      sub.evaluation_status && sub.evaluation_status !== "Pending Evaluation"
        ? sub.evaluation_status
        : "Evaluation Completed"
    );
    setDecision(sub.decision || "Cleared");
    setComments(sub.comments || "");
    setEvalSuccess("");
    setEvalError("");

    try {
      const res = await api.get(`/evaluations/${sub.id}`);
      if (res.data) {
        if (res.data.marks !== null && res.data.marks !== undefined) setMarks(String(res.data.marks));
        if (res.data.max_marks !== null && res.data.max_marks !== undefined) setMaxMarks(Number(res.data.max_marks));
        if (res.data.status && res.data.status !== "Pending Evaluation" && res.data.status !== "Ready for Review") {
          setEvalStatus(res.data.status);
        } else {
          setEvalStatus("Evaluation Completed");
        }
        if (res.data.decision) setDecision(res.data.decision);
        if (res.data.comments) setComments(res.data.comments);
        if (res.data.can_evaluate === false) {
          setEvalError("Read-only: only the assignment creator/owner or an Administrator can evaluate this submission.");
        }
      }
    } catch (e: any) {
      setEvalError(e.response?.data?.detail || "Unable to load evaluation details.");
    }
  };

  const handleSaveEvaluation = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!gradingUpload || savingEval) return;
    setEvalError("");
    setEvalSuccess("");

    // Validate marks strictly against assignment max_marks before sending
    const parsedMarks = marks.trim() === "" ? null : parseFloat(marks);
    if (parsedMarks !== null) {
      if (Number.isNaN(parsedMarks) || parsedMarks < 0) {
        setEvalError("Marks must be a non-negative number.");
        return;
      }
      if (parsedMarks > maxMarks) {
        setEvalError(`Marks cannot exceed assignment maximum (${maxMarks}).`);
        return;
      }
    }

    const nextStatus =
      parsedMarks !== null && (evalStatus === "Pending Evaluation" || evalStatus === "Ready for Review")
        ? decision === "Needs Revision"
          ? "Resubmission Requested"
          : "Evaluation Completed"
        : evalStatus;

    setSavingEval(true);
    try {
      await api.post(`/evaluations/${gradingUpload.id}`, {
        marks: parsedMarks,
        max_marks: maxMarks,
        status: nextStatus,
        decision,
        comments,
      });
      await refreshAll();
      setEvalSuccess("Evaluation saved and synchronized across all portals.");
      setGradingUpload(null);
    } catch (err: any) {
      setEvalError(err.response?.data?.detail || "Failed to save evaluation.");
    } finally {
      setSavingEval(false);
    }
  };

  // Authorized feedback & resubmissions subset
  const feedbackAndResubs = useMemo(() => {
    return allAuthorizedSubs.filter(
      (s) =>
        s.evaluation_status === "Resubmission Requested" ||
        (s.version || 1) > 1 ||
        (s.comments && s.comments.trim().length > 0)
    );
  }, [allAuthorizedSubs]);

  // Authorized section-wise analytics breakdown (latest version per student-assignment)
  const sectionAnalytics = useMemo(() => {
    const latestSubs = allAuthorizedSubs.filter((s) => s.is_latest_version !== false);
    return assignedSections.map((sec: any) => {
      const subs = latestSubs.filter((s) => s.section_name === sec.name);
      const completed = subs.filter((s) => s.evaluation_status === "Evaluation Completed").length;
      const pending = subs.length - completed;
      const flagged = subs.filter(
        (s) =>
          s.analysis_status === "Completed" &&
          s.similarity_score !== null &&
          s.similarity_score !== undefined &&
          s.similarity_score >= 80
      ).length;
      const scored = subs.filter(
        (s) =>
          s.analysis_status === "Completed" &&
          s.similarity_score !== null &&
          s.similarity_score !== undefined
      );
      const avgSim =
        scored.length > 0
          ? (scored.reduce((acc, s) => acc + Number(s.similarity_score), 0) / scored.length).toFixed(1)
          : null;
      return {
        id: sec.id,
        name: sec.name,
        department: sec.department || "Computer Science",
        total: subs.length,
        completed,
        pending,
        flagged,
        avgSim,
        rate: subs.length > 0 ? Math.round((completed / subs.length) * 100) : 0,
      };
    });
  }, [assignedSections, allAuthorizedSubs]);

  if (loading) {
    return (
      <div className="min-h-[calc(100vh-4rem)] flex items-center justify-center">
        <Loader2 className="w-8 h-8 animate-spin text-primary" />
      </div>
    );
  }

  const renderSimilarityBadge = (sub: any) => {
    if (sub.analysis_status === "Analysis Failed") {
      return (
        <span className="inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-bold border bg-rose-500/10 text-rose-600 dark:text-rose-400 border-rose-500/30">
          Analysis Failed
        </span>
      );
    }
    if (sub.analysis_status === "Pending Analysis" || sub.analysis_status === "Processing") {
      return (
        <span className="inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-bold border bg-amber-500/10 text-amber-600 dark:text-amber-400 border-amber-500/30">
          {sub.analysis_status}
        </span>
      );
    }
    if (sub.similarity_score === null || sub.similarity_score === undefined) {
      return (
        <span className="inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-bold border bg-muted text-muted-foreground border-border">
          Unavailable
        </span>
      );
    }
    const score = Number(sub.similarity_score);
    const cls =
      score >= 80
        ? "bg-red-500/10 text-red-600 dark:text-red-400 border-red-500/30"
        : score >= 30
        ? "bg-amber-500/10 text-amber-600 dark:text-amber-400 border-amber-500/30"
        : "bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 border-emerald-500/30";
    return (
      <div className="flex flex-col items-start gap-0.5">
        <span className={`inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-bold border ${cls}`}>
          {score.toFixed(1)}% · {sub.similarity_status || "Clean"}
        </span>
        {sub.reference_student_name && (
          <span className="text-[10px] text-muted-foreground truncate max-w-[150px]" title={sub.reference_file_name || sub.reference_student_name}>
            Ref: {sub.reference_student_name}
            {sub.reference_section_name ? ` (${sub.reference_section_name})` : ""}
          </span>
        )}
      </div>
    );
  };

  const renderStatusCell = (sub: any) => {
    const evalSt = sub.evaluation_status || "Pending Evaluation";
    const cls =
      evalSt === "Evaluation Completed"
        ? "bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 border-emerald-500/30"
        : evalSt === "Resubmission Requested"
        ? "bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30"
        : evalSt === "Under Review"
        ? "bg-blue-500/10 text-blue-600 dark:text-blue-400 border-blue-500/30"
        : evalSt === "Requires Further Review"
        ? "bg-red-500/10 text-red-600 dark:text-red-400 border-red-500/30"
        : "bg-yellow-500/10 text-yellow-600 dark:text-yellow-400 border-yellow-500/30";
    const subBase = (sub.version || 1) > 1 ? "Resubmitted" : "Submitted";
    const label =
      sub.combined_status ||
      (evalSt === "Pending Evaluation"
        ? `${subBase} — Pending Evaluation`
        : evalSt === "Evaluation Completed"
        ? `${subBase} — Evaluated`
        : `${subBase} — ${evalSt}`);
    return (
      <div className="flex flex-col items-start gap-0.5">
        <span className={`inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-semibold border whitespace-nowrap ${cls}`}>
          {label}
        </span>
        <div className="flex items-center gap-1.5">
          {sub.is_late && (
            <span className="text-[10px] font-semibold text-orange-600 dark:text-orange-400">Late</span>
          )}
          {(sub.version || 1) > 1 && (
            <span className="text-[10px] font-semibold text-primary">Resubmitted v{sub.version}</span>
          )}
          {sub.assignment_status && ["Closed", "Archived", "Draft"].includes(sub.assignment_status) && (
            <span className="text-[10px] font-semibold text-muted-foreground">({sub.assignment_status})</span>
          )}
        </div>
      </div>
    );
  };

  const renderAdminLikeTable = (rows: any[], showPagination = true) => (
    <div className="space-y-4">
      <div className="overflow-x-auto rounded-xl border border-border">
        <table className="w-full text-left border-collapse text-xs">
          <thead className="bg-muted/40 border-b border-border text-muted-foreground text-[11px] uppercase font-bold tracking-wider whitespace-nowrap">
            <tr>
              <th className="py-3 px-4">Student &amp; Reg No</th>
              <th className="py-3 px-3">Dept / Section</th>
              <th className="py-3 px-3">Assignment</th>
              <th className="py-3 px-3">File &amp; Version</th>
              <th className="py-3 px-3">Submitted (IST)</th>
              <th className="py-3 px-3">Plagiarism &amp; Ref</th>
              <th className="py-3 px-3">Status</th>
              <th className="py-3 px-3">Marks</th>
              <th className="py-3 px-4 text-right">Actions</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-border">
            {tableLoading ? (
              <tr>
                <td colSpan={9} className="py-12 text-center text-muted-foreground">
                  <Loader2 className="w-5 h-5 animate-spin inline mr-2 text-primary" />
                  Loading submissions...
                </td>
              </tr>
            ) : rows.length > 0 ? (
              rows.map((sub: any) => (
                <tr key={sub.id} className="hover:bg-muted/30 transition-colors">
                  <td className="py-3.5 px-4">
                    <div className="font-bold text-foreground text-sm whitespace-nowrap">
                      {sub.student_name}
                    </div>
                    <div className="text-[11px] text-muted-foreground font-mono">
                      {sub.registration_number || "N/A"}
                    </div>
                  </td>
                  <td className="py-3.5 px-3 whitespace-nowrap">
                    <div className="text-[11px] text-muted-foreground">{sub.department || "N/A"}</div>
                    <span className="inline-block mt-0.5 px-2 py-0.5 rounded-full bg-muted text-[10px] font-bold text-foreground border border-border">
                      {sub.section_name}
                    </span>
                  </td>
                  <td className="py-3.5 px-3">
                    <div className="font-semibold text-foreground truncate max-w-[170px]" title={sub.assignment_title}>
                      {sub.assignment_title || "N/A"}
                    </div>
                    <div className="text-[10px] text-muted-foreground font-mono">
                      {sub.assignment_id ? `ID #${sub.assignment_id}` : "General Upload"}
                    </div>
                  </td>
                  <td className="py-3.5 px-3">
                    <div className="font-medium text-foreground flex items-center gap-1.5">
                      <span className="truncate max-w-[150px]" title={sub.file_name}>
                        {sub.file_name}
                      </span>
                      <span className="px-1.5 py-0.2 rounded text-[10px] font-bold bg-primary/10 text-primary border border-primary/20">
                        v{sub.version || 1}
                      </span>
                    </div>
                    <div className="text-[10px] text-muted-foreground font-mono">{sub.file_size_formatted || "N/A"}</div>
                  </td>
                  <td className="py-3.5 px-3 text-[11px] text-muted-foreground font-mono whitespace-nowrap">
                    {sub.upload_time}
                  </td>
                  <td className="py-3.5 px-3">{renderSimilarityBadge(sub)}</td>
                  <td className="py-3.5 px-3">{renderStatusCell(sub)}</td>
                  <td className="py-3.5 px-3 whitespace-nowrap">
                    {sub.marks !== null && sub.marks !== undefined ? (
                      <div>
                        <span className="font-extrabold text-emerald-600 dark:text-emerald-400 font-mono">
                          {sub.marks} / {sub.max_marks || 100}
                        </span>
                        {sub.evaluated_at && (
                          <div className="text-[10px] text-muted-foreground font-mono">{sub.evaluated_at}</div>
                        )}
                      </div>
                    ) : sub.evaluation_status === "Evaluation Completed" ? (
                      <span className="text-emerald-600 dark:text-emerald-400 font-semibold text-[11px]">Evaluated</span>
                    ) : (
                      <span className="text-muted-foreground italic text-[11px]">Ungraded</span>
                    )}
                  </td>
                  <td className="py-3.5 px-4 text-right">
                    <div className="flex items-center justify-end gap-1 flex-wrap">
                      <button
                        type="button"
                        onClick={() => setPreviewUpload(sub)}
                        className="p-1.5 bg-muted hover:bg-muted/80 text-foreground rounded-lg border border-border transition"
                        title="Preview Document"
                      >
                        <Eye className="w-3.5 h-3.5" />
                      </button>
                      <button
                        type="button"
                        onClick={() => handleDownload(sub)}
                        className="p-1.5 bg-muted hover:bg-muted/80 text-foreground rounded-lg border border-border transition"
                        title="Download Original"
                      >
                        <Download className="w-3.5 h-3.5" />
                      </button>
                      <button
                        type="button"
                        onClick={() => setCompareState({ uploadId: sub.id, initialView: "split" })}
                        className="px-2 py-1 bg-primary/10 hover:bg-primary/20 text-primary rounded-lg border border-primary/20 font-semibold inline-flex items-center gap-1 transition"
                        title="Open Split Document Viewer & Comparison"
                      >
                        <Columns className="w-3 h-3" />
                        <span>Compare</span>
                      </button>
                      {sub.can_evaluate !== false ? (
                        <button
                          type="button"
                          onClick={() => openGradingModal(sub)}
                          className="px-2 py-1 bg-emerald-500/10 hover:bg-emerald-500/20 text-emerald-700 dark:text-emerald-300 rounded-lg border border-emerald-500/20 font-semibold inline-flex items-center gap-1 transition"
                          title="Evaluate & Record Marks"
                        >
                          <Edit3 className="w-3 h-3" />
                          <span>Evaluate</span>
                        </button>
                      ) : (
                        <span className="px-2 py-1 bg-muted text-muted-foreground rounded-lg border border-border text-[10px] font-semibold">
                          Read-Only
                        </span>
                      )}
                      {(sub.comments || sub.decision) && (
                        <button
                          type="button"
                          onClick={() => setFeedbackViewUpload(sub)}
                          className="p-1.5 bg-blue-500/10 hover:bg-blue-500/20 text-blue-600 dark:text-blue-400 rounded-lg border border-blue-500/20 transition"
                          title="View Feedback"
                        >
                          <MessageSquare className="w-3.5 h-3.5" />
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => openHistoryModal(sub)}
                        className="p-1.5 bg-muted hover:bg-muted/80 text-foreground rounded-lg border border-border transition"
                        title="View Submission History"
                      >
                        <History className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  </td>
                </tr>
              ))
            ) : (
              <tr>
                <td colSpan={9} className="py-12 text-center text-muted-foreground text-sm">
                  No authorized submissions match the selected filters.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      {/* Pagination */}
      {showPagination && totalItems > 0 && (
        <div className="flex flex-col sm:flex-row items-center justify-between gap-3 text-xs text-muted-foreground">
          <div>
            Showing{" "}
            <strong className="text-foreground">
              {(page - 1) * pageSize + 1}–{Math.min(page * pageSize, totalItems)}
            </strong>{" "}
            of <strong className="text-foreground">{totalItems}</strong> submission(s)
          </div>
          <div className="flex items-center gap-2">
            <select
              value={pageSize}
              onChange={(e) => {
                setPageSize(Number(e.target.value));
                setPage(1);
              }}
              className="px-2 py-1 rounded-lg bg-card border border-border text-foreground"
            >
              <option value={10}>10 / page</option>
              <option value={15}>15 / page</option>
              <option value={25}>25 / page</option>
              <option value={50}>50 / page</option>
            </select>
            <button
              type="button"
              disabled={page <= 1}
              onClick={() => setPage((p) => Math.max(1, p - 1))}
              className="p-1.5 rounded-lg border border-border bg-card hover:bg-muted disabled:opacity-30"
            >
              <ChevronLeft className="w-4 h-4" />
            </button>
            <span className="font-mono px-1">
              Page {page} / {totalPages}
            </span>
            <button
              type="button"
              disabled={page >= totalPages}
              onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
              className="p-1.5 rounded-lg border border-border bg-card hover:bg-muted disabled:opacity-30"
            >
              <ChevronRight className="w-4 h-4" />
            </button>
          </div>
        </div>
      )}
    </div>
  );

  const renderFilterToolbar = () => (
    <div className="p-4 rounded-2xl bg-muted/20 border border-border space-y-3">
      <div className="flex flex-col md:flex-row gap-3">
        <div className="relative flex-1">
          <Search className="w-4 h-4 text-muted-foreground absolute left-3 top-1/2 -translate-y-1/2" />
          <input
            type="text"
            placeholder="Search student, reg no, filename, assignment title or ID..."
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            className="w-full pl-9 pr-4 py-2 bg-card border border-border rounded-xl text-xs text-foreground focus:outline-none focus:ring-2 focus:ring-primary/20"
          />
        </div>
        <select
          value={sortBy}
          onChange={(e) => {
            setSortBy(e.target.value);
            setPage(1);
          }}
          className="px-3 py-2 bg-card border border-border rounded-xl text-xs font-medium text-foreground"
        >
          <option value="pending_first">Sort: Pending Evaluation First</option>
          <option value="newest">Sort: Newest Submissions First</option>
          <option value="oldest">Sort: Oldest Submissions First</option>
          <option value="similarity_desc">Sort: Highest Similarity First</option>
          <option value="evaluated">Sort: Evaluated Submissions First</option>
        </select>
        <button
          type="button"
          onClick={resetFilters}
          className="px-3 py-2 bg-card hover:bg-muted border border-border rounded-xl text-xs font-semibold text-foreground inline-flex items-center gap-1.5"
        >
          <RotateCcw className="w-3.5 h-3.5" /> Reset
        </button>
      </div>

      <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2.5">
        <select
          value={filterSection}
          onChange={(e) => {
            setFilterSection(e.target.value);
            setPage(1);
          }}
          className="px-2.5 py-1.5 bg-card border border-border rounded-xl text-xs text-foreground"
        >
          <option value="">All Assigned Sections</option>
          {assignedSections.map((sec: any) => (
            <option key={sec.id} value={sec.name}>
              {sec.name}
            </option>
          ))}
        </select>

        <select
          value={filterAssignmentId}
          onChange={(e) => {
            setFilterAssignmentId(e.target.value);
            setPage(1);
          }}
          className="px-2.5 py-1.5 bg-card border border-border rounded-xl text-xs text-foreground"
        >
          <option value="">All Assignments</option>
          {summary.assignments.map((a) => (
            <option key={a.id} value={a.id}>
              #{a.id} · {a.title}
            </option>
          ))}
        </select>

        <select
          value={filterSubStatus}
          onChange={(e) => {
            setFilterSubStatus(e.target.value);
            setPage(1);
          }}
          className="px-2.5 py-1.5 bg-card border border-border rounded-xl text-xs text-foreground"
        >
          <option value="">All Submission States</option>
          <option value="on_time">On-Time Only</option>
          <option value="late">Late Only</option>
          <option value="resubmitted">Resubmitted (v2+)</option>
        </select>

        <select
          value={filterPlagStatus}
          onChange={(e) => {
            setFilterPlagStatus(e.target.value);
            setPage(1);
          }}
          className="px-2.5 py-1.5 bg-card border border-border rounded-xl text-xs text-foreground"
        >
          <option value="">All Plagiarism States</option>
          <option value="exact">Exact Duplicate (100%)</option>
          <option value="high">High Overlap (&ge;80%)</option>
          <option value="moderate">Moderate (30–79%)</option>
          <option value="clean">Clean (&lt;30%)</option>
          <option value="pending">Pending Analysis</option>
          <option value="failed">Analysis Failed</option>
        </select>

        <select
          value={filterEvalStatus}
          onChange={(e) => {
            setFilterEvalStatus(e.target.value);
            setPage(1);
          }}
          className="px-2.5 py-1.5 bg-card border border-border rounded-xl text-xs text-foreground"
        >
          <option value="">All Evaluation States</option>
          <option value="pending">Pending / In Progress</option>
          <option value="Pending Evaluation">Pending Evaluation</option>
          <option value="Under Review">Under Review</option>
          <option value="Evaluation Completed">Evaluated</option>
          <option value="Resubmission Requested">Resubmission Requested</option>
          <option value="Requires Further Review">Requires Further Review</option>
        </select>

        <div className="flex items-center gap-1 col-span-2 sm:col-span-1">
          <input
            type="date"
            value={dateFrom}
            onChange={(e) => {
              setDateFrom(e.target.value);
              setPage(1);
            }}
            className="w-full px-2 py-1.5 bg-card border border-border rounded-xl text-[11px] text-foreground"
            title="Submitted from date (IST)"
          />
          <input
            type="date"
            value={dateTo}
            onChange={(e) => {
              setDateTo(e.target.value);
              setPage(1);
            }}
            className="w-full px-2 py-1.5 bg-card border border-border rounded-xl text-[11px] text-foreground"
            title="Submitted to date (IST)"
          />
        </div>
      </div>
    </div>
  );

  const navTabs: { id: EvaluatorTab; label: string; icon: any; badge?: number }[] = [
    { id: "overview", label: "Overview", icon: ShieldCheck },
    { id: "assignments", label: "My Assigned Assignments", icon: BookOpen },
    { id: "submitted", label: "My Submissions", icon: FileText, badge: summary.total },
    { id: "evaluation", label: "Evaluation", icon: ClipboardCheck, badge: summary.pending },
    { id: "feedback", label: "Feedback & Resubmissions", icon: MessageSquare, badge: feedbackAndResubs.length },
    { id: "analytics", label: "Analytics", icon: BarChart3 },
  ];

  return (
    <div className="container mx-auto px-4 py-8 max-w-7xl space-y-6">
      {/* Header */}
      <div className="flex flex-col md:flex-row md:items-center justify-between pb-5 border-b border-border gap-4">
        <div>
          <div className="inline-flex items-center gap-1.5 px-3 py-1 rounded-full text-xs font-semibold bg-primary/10 text-primary border border-primary/20 mb-2">
            <ClipboardCheck className="w-3.5 h-3.5" />
            <span>Evaluator Workspace · {summary.assignments.length} Owned Assignment(s)</span>
          </div>
          <h1 className="text-2xl sm:text-3xl font-extrabold text-foreground">Evaluator Dashboard</h1>
          <p className="text-muted-foreground mt-1 text-sm">
            Manage assignments you created or assigned, inspect their student submissions side-by-side, verify plagiarism evidence, and record marks.
          </p>
        </div>

        <button
          onClick={() => setIsCreateModalOpen(true)}
          className="self-start md:self-auto px-4 py-2 bg-primary hover:bg-primary/90 text-primary-foreground text-xs sm:text-sm font-semibold rounded-xl shadow-md transition-all flex items-center gap-1.5"
        >
          <Plus className="w-4 h-4" />
          <span>New Assignment</span>
        </button>
      </div>

      {/* Section Navigation Tabs */}
      <div className="flex items-center gap-1.5 overflow-x-auto pb-1 border-b border-border">
        {navTabs.map((t) => {
          const Icon = t.icon;
          const active = activeTab === t.id;
          return (
            <button
              key={t.id}
              type="button"
              onClick={() => switchTab(t.id)}
              className={`px-3.5 py-2 rounded-t-xl text-xs font-bold inline-flex items-center gap-1.5 whitespace-nowrap border-b-2 transition-colors ${
                active
                  ? "border-primary text-primary bg-primary/5"
                  : "border-transparent text-muted-foreground hover:text-foreground hover:bg-muted/40"
              }`}
            >
              <Icon className="w-3.5 h-3.5" />
              <span>{t.label}</span>
              {typeof t.badge === "number" && (
                <span
                  className={`px-1.5 py-0.2 rounded-full text-[10px] font-mono ${
                    active ? "bg-primary text-primary-foreground" : "bg-muted text-muted-foreground"
                  }`}
                >
                  {t.badge}
                </span>
              )}
            </button>
          );
        })}
      </div>

      {loadError && (
        <div className="p-4 rounded-xl bg-rose-500/10 border border-rose-500/20 text-rose-600 dark:text-rose-400 text-xs font-semibold flex items-center gap-2">
          <AlertTriangle className="w-4 h-4 shrink-0" />
          <span>{loadError}</span>
        </div>
      )}

      {evalSuccess && !gradingUpload && (
        <div className="p-3.5 rounded-xl bg-emerald-500/10 border border-emerald-500/20 text-emerald-700 dark:text-emerald-300 text-xs font-semibold flex items-center justify-between gap-2">
          <span className="flex items-center gap-2">
            <CheckCircle className="w-4 h-4 shrink-0" />
            {evalSuccess}
          </span>
          <button onClick={() => setEvalSuccess("")} className="underline text-[11px]">Dismiss</button>
        </div>
      )}

      {/* TAB 1: OVERVIEW */}
      {activeTab === "overview" && (
        <div className="space-y-6">
          <div className="grid grid-cols-2 lg:grid-cols-6 gap-4">
            <div className="p-4 rounded-2xl bg-card border border-border shadow-sm">
              <p className="text-[10px] uppercase font-bold text-muted-foreground">Assigned Sections</p>
              <h4 className="text-2xl font-black text-foreground mt-1">{assignedSections.length}</h4>
              <p className="text-[10px] text-muted-foreground mt-1 truncate">
                {assignedSections.map((s: any) => s.name).join(", ") || "None"}
              </p>
            </div>
            <div className="p-4 rounded-2xl bg-card border border-border shadow-sm">
              <p className="text-[10px] uppercase font-bold text-muted-foreground">Authorized Subs</p>
              <h4 className="text-2xl font-black text-foreground mt-1">{summary.total}</h4>
              <p className="text-[10px] text-primary mt-1">{summary.assignments.length} assignment(s)</p>
            </div>
            <div className="p-4 rounded-2xl bg-card border border-border shadow-sm">
              <p className="text-[10px] uppercase font-bold text-muted-foreground">Pending Eval</p>
              <h4 className="text-2xl font-black text-amber-500 mt-1">{summary.pending}</h4>
              <p className="text-[10px] text-muted-foreground mt-1">Awaiting marks</p>
            </div>
            <div className="p-4 rounded-2xl bg-card border border-border shadow-sm">
              <p className="text-[10px] uppercase font-bold text-muted-foreground">Evaluated</p>
              <h4 className="text-2xl font-black text-emerald-500 mt-1">{summary.evaluated}</h4>
              <p className="text-[10px] text-muted-foreground mt-1">Completed</p>
            </div>
            <div className="p-4 rounded-2xl bg-card border border-border shadow-sm">
              <p className="text-[10px] uppercase font-bold text-muted-foreground">Flagged (&ge;80%)</p>
              <h4 className="text-2xl font-black text-rose-500 mt-1">{summary.flagged}</h4>
              <p className="text-[10px] text-muted-foreground mt-1">High overlap</p>
            </div>
            <div className="p-4 rounded-2xl bg-card border border-border shadow-sm">
              <p className="text-[10px] uppercase font-bold text-muted-foreground">Pending/Failed AI</p>
              <h4 className="text-2xl font-black text-muted-foreground mt-1">{summary.failed_or_pending_analysis}</h4>
              <p className="text-[10px] text-muted-foreground mt-1">Excluded from clean</p>
            </div>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
            <button
              onClick={() => switchTab("evaluation")}
              className="p-5 rounded-2xl bg-card border border-border hover:border-primary/50 text-left transition space-y-1 shadow-sm"
            >
              <ClipboardCheck className="w-5 h-5 text-primary" />
              <div className="text-sm font-bold text-foreground">Open Evaluation Workspace</div>
              <p className="text-xs text-muted-foreground">Review pending submissions, inspect split document highlights, and record marks.</p>
            </button>
            <button
              onClick={() => switchTab("submitted")}
              className="p-5 rounded-2xl bg-card border border-border hover:border-primary/50 text-left transition space-y-1 shadow-sm"
            >
              <FileText className="w-5 h-5 text-emerald-500" />
              <div className="text-sm font-bold text-foreground">Browse My Submissions</div>
              <p className="text-xs text-muted-foreground">Filter, sort, search, download, and inspect history for assignments you created.</p>
            </button>
            <button
              onClick={() => switchTab("assignments")}
              className="p-5 rounded-2xl bg-card border border-border hover:border-primary/50 text-left transition space-y-1 shadow-sm"
            >
              <BookOpen className="w-5 h-5 text-amber-500" />
              <div className="text-sm font-bold text-foreground">My Assigned Assignments</div>
              <p className="text-xs text-muted-foreground">Open, activate, or pause coursework assignments owned by your account.</p>
            </button>
          </div>
        </div>
      )}

      {/* TAB 2: MY ASSIGNED ASSIGNMENTS */}
      {activeTab === "assignments" && (
        <AssignmentsManagementView
          userRole="evaluator"
          token={token}
          onCreateClick={() => setIsCreateModalOpen(true)}
          refreshTrigger={refreshAssignmentsTrigger}
          headingTitle="My Assigned Assignments"
          headingSubtitle="Assignments you created or assigned. Open any assignment to inspect and evaluate its student submissions."
          onOpenSubmissions={(aid) => {
            setFilterAssignmentId(String(aid));
            setFilterEvalStatus("");
            setSortBy("newest");
            setPage(1);
            setActiveTab("submitted");
          }}
        />
      )}

      {/* TAB 3: MY SUBMISSIONS (ADMIN-LIKE FULL VIEW, OWNED ASSIGNMENTS ONLY) */}
      {activeTab === "submitted" && (
        <div className="p-5 sm:p-6 rounded-2xl bg-card border border-border shadow-sm space-y-4">
          <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
            <div>
              <h2 className="text-lg font-bold text-foreground">My Submissions</h2>
              <p className="text-xs text-muted-foreground">
                Student submissions belonging strictly to assignments you created or assigned.
              </p>
            </div>
            <div className="flex items-center gap-2 self-start">
              {filterAssignmentId && (
                <button
                  type="button"
                  onClick={() => {
                    setFilterAssignmentId("");
                    setPage(1);
                  }}
                  className="text-xs font-semibold px-3 py-1 rounded-full bg-primary/10 text-primary border border-primary/20 hover:bg-primary/20 transition inline-flex items-center gap-1"
                >
                  <span>Assignment #{filterAssignmentId}</span>
                  <X className="w-3 h-3" />
                </button>
              )}
              <span className="text-xs font-semibold px-3 py-1 rounded-full bg-muted border border-border">
                {totalItems} matching record(s)
              </span>
            </div>
          </div>
          {renderFilterToolbar()}
          {renderAdminLikeTable(items, true)}
        </div>
      )}

      {/* TAB 4: EVALUATION (CENTRAL WORKSPACE) */}
      {activeTab === "evaluation" && (
        <div className="p-5 sm:p-6 rounded-2xl bg-card border border-border shadow-sm space-y-4">
          <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
            <div>
              <h2 className="text-lg font-bold text-foreground flex items-center gap-2">
                <ClipboardCheck className="w-5 h-5 text-primary" />
                <span>Evaluation Workspace</span>
              </h2>
              <p className="text-xs text-muted-foreground">
                Central queue for evaluating submissions on assignments you created/assigned. Marks are never auto-assigned based on similarity.
              </p>
            </div>
            <div className="flex items-center gap-2 flex-wrap">
              <button
                type="button"
                onClick={() => {
                  setFilterEvalStatus("pending");
                  setSortBy("pending_first");
                  setPage(1);
                }}
                className={`px-3 py-1.5 rounded-xl text-xs font-bold border transition ${
                  filterEvalStatus === "pending"
                    ? "bg-primary text-primary-foreground border-primary"
                    : "bg-muted text-foreground border-border"
                }`}
              >
                Pending Queue ({summary.pending})
              </button>
              <button
                type="button"
                onClick={() => {
                  setFilterEvalStatus("");
                  setPage(1);
                }}
                className={`px-3 py-1.5 rounded-xl text-xs font-bold border transition ${
                  filterEvalStatus === ""
                    ? "bg-primary text-primary-foreground border-primary"
                    : "bg-muted text-foreground border-border"
                }`}
              >
                All Authorized ({summary.total})
              </button>
            </div>
          </div>

          {renderFilterToolbar()}
          {renderAdminLikeTable(items, true)}
        </div>
      )}

      {/* TAB 5: FEEDBACK & RESUBMISSIONS */}
      {activeTab === "feedback" && (
        <div className="p-5 sm:p-6 rounded-2xl bg-card border border-border shadow-sm space-y-4">
          <div>
            <h2 className="text-lg font-bold text-foreground">Feedback &amp; Resubmissions</h2>
            <p className="text-xs text-muted-foreground">
              Track revision requests, submitted resubmission versions (v2+), and recorded evaluator feedback.
            </p>
          </div>
          {renderAdminLikeTable(feedbackAndResubs, false)}
        </div>
      )}

      {/* TAB 6: ANALYTICS (AUTHORIZED SECTIONS ONLY) */}
      {activeTab === "analytics" && (
        <div className="space-y-6">
          <div className="p-6 rounded-2xl bg-card border border-border shadow-sm">
            <h2 className="text-lg font-bold text-foreground mb-1">Plagiarism Severity Distribution (My Owned Assignments)</h2>
            <p className="text-xs text-muted-foreground mb-4">
              Calculated from completed authoritative analyses across assignments you created or assigned.
            </p>
            <Charts stats={summary.severity_distribution || {}} />
          </div>

          <div className="p-6 rounded-2xl bg-card border border-border shadow-sm space-y-4">
            <h2 className="text-lg font-bold text-foreground">Section Evaluation Breakdown</h2>
            <div className="overflow-x-auto rounded-xl border border-border">
              <table className="w-full text-left border-collapse text-xs">
                <thead className="bg-muted/40 border-b border-border text-muted-foreground text-[11px] uppercase font-bold">
                  <tr>
                    <th className="py-3 px-4">Section</th>
                    <th className="py-3 px-3">Department</th>
                    <th className="py-3 px-3">Submissions</th>
                    <th className="py-3 px-3">Evaluated</th>
                    <th className="py-3 px-3">Pending</th>
                    <th className="py-3 px-3">Flagged (&ge;80%)</th>
                    <th className="py-3 px-3">Avg Similarity</th>
                    <th className="py-3 px-4 text-right">Progress</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border">
                  {sectionAnalytics.length > 0 ? (
                    sectionAnalytics.map((sec) => (
                      <tr key={sec.id} className="hover:bg-muted/30">
                        <td className="py-3 px-4 font-bold text-primary">{sec.name}</td>
                        <td className="py-3 px-3 text-muted-foreground">{sec.department}</td>
                        <td className="py-3 px-3 font-semibold">{sec.total}</td>
                        <td className="py-3 px-3 text-emerald-600 dark:text-emerald-400 font-bold">{sec.completed}</td>
                        <td className="py-3 px-3 text-amber-600 dark:text-amber-400 font-bold">{sec.pending}</td>
                        <td className="py-3 px-3 text-rose-600 dark:text-rose-400 font-bold">{sec.flagged}</td>
                        <td className="py-3 px-3 font-mono">{sec.avgSim !== null ? `${sec.avgSim}%` : "N/A"}</td>
                        <td className="py-3 px-4 text-right">
                          <span className="px-2 py-0.5 rounded-full bg-muted border border-border font-bold">
                            {sec.rate}%
                          </span>
                        </td>
                      </tr>
                    ))
                  ) : (
                    <tr>
                      <td colSpan={8} className="py-8 text-center text-muted-foreground">
                        No sections are currently assigned to your evaluator account.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      )}

      {/* Create Assignment Modal */}
      <CreateAssignmentModal
        isOpen={isCreateModalOpen}
        onClose={() => setIsCreateModalOpen(false)}
        onSuccess={() => {
          setRefreshAssignmentsTrigger((prev) => prev + 1);
          refreshAll();
        }}
        token={token}
      />

      {/* Evaluation Modal */}
      {gradingUpload && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-background/80 backdrop-blur-md">
          <div className="bg-card w-full max-w-xl p-6 rounded-2xl border border-border space-y-5 shadow-2xl text-foreground max-h-[92vh] overflow-y-auto">
            <div className="flex items-center justify-between pb-3 border-b border-border">
              <h3 className="text-lg font-bold text-foreground flex items-center gap-2">
                <Edit3 className="w-5 h-5 text-emerald-500" /> Academic Evaluation
              </h3>
              <button
                onClick={() => setGradingUpload(null)}
                className="text-muted-foreground hover:text-foreground p-1 rounded-lg"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <div className="p-4 bg-muted/30 rounded-xl border border-border text-xs space-y-2">
              <div className="flex flex-wrap justify-between gap-2">
                <div>
                  Student: <span className="text-foreground font-bold">{gradingUpload.student_name}</span> ({gradingUpload.registration_number})
                </div>
                <div>
                  Section: <span className="text-primary font-bold">{gradingUpload.section_name}</span>
                </div>
              </div>
              <div>
                Assignment:{" "}
                <span className="text-foreground font-medium">
                  {gradingUpload.assignment_title || gradingUpload.file_name}
                  {gradingUpload.assignment_id ? ` (ID #${gradingUpload.assignment_id})` : ""}
                </span>
              </div>
              <div className="flex items-center gap-3 flex-wrap pt-1">
                <span>
                  Plagiarism:{" "}
                  <strong className="text-foreground">
                    {gradingUpload.analysis_status === "Analysis Failed"
                      ? "Analysis Failed"
                      : gradingUpload.analysis_status && gradingUpload.analysis_status !== "Completed"
                      ? gradingUpload.analysis_status
                      : gradingUpload.similarity_score !== null && gradingUpload.similarity_score !== undefined
                      ? `${Number(gradingUpload.similarity_score).toFixed(1)}% (${gradingUpload.similarity_status})`
                      : "Unavailable"}
                  </strong>
                </span>
                {gradingUpload.reference_student_name && (
                  <span className="text-muted-foreground">
                    Ref: <strong className="text-foreground">{gradingUpload.reference_student_name}</strong>
                  </span>
                )}
              </div>
              <div className="flex items-center gap-2 pt-2">
                <button
                  type="button"
                  onClick={() => setPreviewUpload(gradingUpload)}
                  className="px-2.5 py-1 bg-card hover:bg-muted border border-border rounded-lg font-semibold inline-flex items-center gap-1"
                >
                  <Eye className="w-3 h-3" /> Preview
                </button>
                <button
                  type="button"
                  onClick={() => setCompareState({ uploadId: gradingUpload.id, initialView: "split" })}
                  className="px-2.5 py-1 bg-primary/10 hover:bg-primary/20 text-primary border border-primary/20 rounded-lg font-semibold inline-flex items-center gap-1"
                >
                  <Columns className="w-3 h-3" /> Open Split Viewer
                </button>
                <button
                  type="button"
                  onClick={() => openHistoryModal(gradingUpload)}
                  className="px-2.5 py-1 bg-card hover:bg-muted border border-border rounded-lg font-semibold inline-flex items-center gap-1"
                >
                  <History className="w-3 h-3" /> History
                </button>
              </div>
            </div>

            {evalError && (
              <div className="p-3 bg-rose-500/10 border border-rose-500/30 text-rose-600 dark:text-rose-400 text-xs font-semibold rounded-xl flex items-center gap-2">
                <AlertTriangle className="w-4 h-4 shrink-0" /> {evalError}
              </div>
            )}
            {evalSuccess && (
              <div className="p-3 bg-emerald-500/10 border border-emerald-500/30 text-emerald-600 dark:text-emerald-400 text-xs font-semibold rounded-xl flex items-center gap-2">
                <CheckCircle className="w-4 h-4 shrink-0" /> {evalSuccess}
              </div>
            )}

            <form onSubmit={handleSaveEvaluation} className="space-y-4 text-xs">
              <div className="grid grid-cols-2 gap-4">
                <div>
                  <label className="block text-[11px] font-bold uppercase tracking-wider text-muted-foreground mb-1">
                    Marks Awarded
                  </label>
                  <input
                    type="number"
                    step="0.5"
                    min="0"
                    max={maxMarks}
                    placeholder={`0 – ${maxMarks}`}
                    className="w-full px-3 py-2 bg-muted/40 border border-border rounded-xl text-foreground font-bold focus:ring-2 focus:ring-primary/20 outline-none"
                    value={marks}
                    onChange={(e) => {
                      const v = e.target.value;
                      setMarks(v);
                      if (v.trim() !== "" && (evalStatus === "Pending Evaluation" || evalStatus === "Ready for Review")) {
                        setEvalStatus("Evaluation Completed");
                      }
                    }}
                  />
                </div>
                <div>
                  <label className="block text-[11px] font-bold uppercase tracking-wider text-muted-foreground mb-1">
                    Max Marks
                  </label>
                  <input
                    type="number"
                    disabled
                    className="w-full px-3 py-2 bg-muted/20 border border-border rounded-xl text-muted-foreground font-bold"
                    value={maxMarks}
                  />
                </div>
              </div>

              <div>
                <label className="block text-[11px] font-bold uppercase tracking-wider text-muted-foreground mb-1">
                  Evaluation Status
                </label>
                <select
                  className="w-full px-3 py-2 bg-muted/40 border border-border rounded-xl text-foreground outline-none"
                  value={evalStatus}
                  onChange={(e) => setEvalStatus(e.target.value)}
                >
                  <option value="Evaluation Completed">Evaluated (Evaluation Completed)</option>
                  <option value="Under Review">Under Review</option>
                  <option value="Resubmission Requested">Resubmission Requested</option>
                  <option value="Requires Further Review">Requires Further Review</option>
                  <option value="Pending Evaluation">Pending Evaluation</option>
                </select>
              </div>

              <div>
                <label className="block text-[11px] font-bold uppercase tracking-wider text-muted-foreground mb-1">
                  Academic Integrity Decision
                </label>
                <select
                  className="w-full px-3 py-2 bg-muted/40 border border-border rounded-xl text-foreground outline-none"
                  value={decision}
                  onChange={(e) => setDecision(e.target.value)}
                >
                  <option value="Cleared">Cleared (Original Work)</option>
                  <option value="Needs Revision">Needs Revision / Minor Citation Issues</option>
                  <option value="Academic Overlap Flagged">Academic Overlap Flagged (High Similarity)</option>
                </select>
              </div>

              <div>
                <label className="block text-[11px] font-bold uppercase tracking-wider text-muted-foreground mb-1">
                  Evaluator Feedback &amp; Remarks
                </label>
                <textarea
                  rows={4}
                  placeholder="Provide constructive remarks for the student..."
                  className="w-full px-3 py-2 bg-muted/40 border border-border rounded-xl text-foreground outline-none resize-none"
                  value={comments}
                  onChange={(e) => setComments(e.target.value)}
                />
              </div>

              <div className="flex justify-end gap-3 pt-3 border-t border-border">
                <button
                  type="button"
                  onClick={() => setGradingUpload(null)}
                  className="px-4 py-2 bg-muted hover:bg-muted/80 text-foreground font-semibold rounded-xl text-xs border border-border"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={savingEval}
                  className="px-4 py-2 bg-emerald-600 hover:bg-emerald-700 text-white rounded-xl text-xs font-bold flex items-center gap-1.5 shadow-md disabled:opacity-50"
                >
                  {savingEval ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <CheckCircle className="w-3.5 h-3.5" />}
                  <span>Save Evaluation</span>
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* View Feedback Modal */}
      {feedbackViewUpload && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-background/80 backdrop-blur-md">
          <div className="bg-card w-full max-w-lg p-6 rounded-2xl border border-border space-y-4 shadow-2xl">
            <div className="flex items-center justify-between border-b border-border pb-3">
              <h3 className="text-base font-bold text-foreground flex items-center gap-2">
                <MessageSquare className="w-4 h-4 text-primary" /> Recorded Evaluation Feedback
              </h3>
              <button onClick={() => setFeedbackViewUpload(null)} className="text-muted-foreground hover:text-foreground">
                <X className="w-4 h-4" />
              </button>
            </div>
            <div className="text-xs space-y-2">
              <p><strong>Student:</strong> {feedbackViewUpload.student_name} ({feedbackViewUpload.section_name})</p>
              <p><strong>Assignment:</strong> {feedbackViewUpload.assignment_title || feedbackViewUpload.file_name}</p>
              <p><strong>Status:</strong> {feedbackViewUpload.evaluation_status}</p>
              <p><strong>Decision:</strong> {feedbackViewUpload.decision || "—"}</p>
              <p><strong>Marks:</strong> {feedbackViewUpload.marks !== null && feedbackViewUpload.marks !== undefined ? `${feedbackViewUpload.marks} / ${feedbackViewUpload.max_marks || 100}` : "Ungraded"}</p>
              <div className="p-3 rounded-xl bg-muted/40 border border-border whitespace-pre-wrap leading-relaxed">
                {feedbackViewUpload.comments || "No written remarks recorded."}
              </div>
            </div>
            <div className="flex justify-end gap-2 pt-2 border-t border-border">
              {feedbackViewUpload.can_evaluate !== false && (
                <button
                  onClick={() => {
                    const target = feedbackViewUpload;
                    setFeedbackViewUpload(null);
                    openGradingModal(target);
                  }}
                  className="px-3 py-1.5 bg-primary text-primary-foreground rounded-xl text-xs font-semibold"
                >
                  Edit Evaluation
                </button>
              )}
              <button
                onClick={() => setFeedbackViewUpload(null)}
                className="px-3 py-1.5 bg-muted border border-border rounded-xl text-xs font-semibold"
              >
                Close
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Submission History Modal */}
      {(historyLoading || historyData || historyError) && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-background/80 backdrop-blur-md">
          <div className="bg-card w-full max-w-2xl p-6 rounded-2xl border border-border space-y-4 shadow-2xl max-h-[85vh] overflow-y-auto">
            <div className="flex items-center justify-between border-b border-border pb-3">
              <h3 className="text-base font-bold text-foreground flex items-center gap-2">
                <History className="w-4 h-4 text-primary" /> Submission Version History
              </h3>
              <button
                onClick={() => {
                  setHistoryData(null);
                  setHistoryError(null);
                  setHistoryLoading(false);
                }}
                className="text-muted-foreground hover:text-foreground"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            {historyLoading ? (
              <div className="py-10 text-center text-muted-foreground text-xs">
                <Loader2 className="w-5 h-5 animate-spin inline mr-2 text-primary" /> Loading version lineage...
              </div>
            ) : historyError ? (
              <div className="p-3 rounded-xl bg-rose-500/10 border border-rose-500/20 text-rose-600 text-xs">
                {historyError}
              </div>
            ) : historyData ? (
              <div className="space-y-3 text-xs">
                <p className="text-muted-foreground">
                  Student: <strong className="text-foreground">{historyData.student_name}</strong>
                  {historyData.assignment_id ? ` · Assignment ID #${historyData.assignment_id}` : ""}
                </p>
                <div className="space-y-2">
                  {historyData.versions.map((v: any) => (
                    <div key={v.id} className="p-3.5 rounded-xl border border-border bg-muted/20 flex flex-col sm:flex-row sm:items-center justify-between gap-2">
                      <div className="space-y-0.5 min-w-0">
                        <div className="flex items-center gap-2 flex-wrap">
                          <span className="px-2 py-0.5 rounded bg-primary/10 text-primary font-bold font-mono text-[10px]">
                            v{v.version || 1}
                          </span>
                          {v.is_latest_version && (
                            <span className="px-2 py-0.5 rounded bg-emerald-500/10 text-emerald-600 font-bold text-[10px]">
                              Latest
                            </span>
                          )}
                          <span className="font-semibold text-foreground truncate">{v.file_name}</span>
                        </div>
                        <div className="text-[11px] text-muted-foreground">
                          {v.upload_time} · {v.evaluation_status}
                          {v.marks !== null && v.marks !== undefined ? ` · ${v.marks}/${v.max_marks || 100}` : ""}
                        </div>
                      </div>
                      <div className="flex items-center gap-1.5 shrink-0">
                        {renderSimilarityBadge(v)}
                        <button
                          onClick={() => {
                            setHistoryData(null);
                            setCompareState({ uploadId: v.id, initialView: "split" });
                          }}
                          className="px-2 py-1 bg-primary/10 text-primary rounded-lg font-semibold border border-primary/20"
                        >
                          Compare
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            ) : null}
          </div>
        </div>
      )}

      {/* Split Document Viewer / Comparison Modal */}
      {compareState && (
        <DuplicateCompareModal
          uploadId={compareState.uploadId}
          initialView={compareState.initialView}
          onClose={() => {
            setCompareState(null);
            refreshAll();
          }}
          onUpdated={refreshAll}
        />
      )}

      {/* Preview Modal */}
      {previewUpload && (
        <DocumentPreviewModal upload={previewUpload} onClose={() => setPreviewUpload(null)} />
      )}
    </div>
  );
}
