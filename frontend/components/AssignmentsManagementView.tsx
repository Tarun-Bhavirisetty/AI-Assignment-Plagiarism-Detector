"use client";

import React, { useState, useEffect } from "react";
import api from "@/lib/api";
import {
  BookOpen,
  Calendar,
  Clock,
  Users,
  CheckCircle2,
  AlertTriangle,
  Plus,
  BarChart3,
  Search,
  Filter,
  Power,
  AlertCircle,
} from "lucide-react";
import { DeadlineCountdown } from "./DeadlineCountdown";
import { AssignmentAnalyticsModal } from "./AssignmentAnalyticsModal";

interface SectionAllocation {
  id: number;
  name: string;
  is_active?: boolean;
}

interface AssignmentRecord {
  id: number;
  title: string;
  subject?: string;
  description?: string;
  category?: string;
  instructions?: string;
  creator_id?: number | null;
  creator_name?: string;
  is_owner?: boolean;
  can_evaluate?: boolean;
  needs_owner_review?: boolean;
  created_at?: string;
  department: string;
  start_date: string;
  due_date: string;
  allow_late_submissions: boolean;
  late_deadline?: string | null;
  max_marks: number;
  allowed_formats: string;
  max_file_size_mb: number;
  status: string;
  sections?: (SectionAllocation | string)[];
  can_manage_status?: boolean;
  manageable_section_ids?: number[];
  eligible_students?: number;
  eligible_students_count?: number;
  submissions_count?: number;
  total_submissions_received?: number;
  pending_count?: number;
  pending_submissions_count?: number;
  pending_evaluations_count?: number;
  evaluated_count?: number;
  evaluated_submissions_count?: number;
  late_count?: number;
  late_submissions_count?: number;
  flagged_submissions_count?: number;
  pending_analysis_count?: number;
  analysis_failed_count?: number;
  completion_rate?: number;
}

const formatIST = (iso?: string | null) => {
  if (!iso) return "N/A";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return (
    d.toLocaleString("en-IN", {
      timeZone: "Asia/Kolkata",
      day: "2-digit",
      month: "short",
      year: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      hour12: true,
    }) + " IST"
  );
};

interface AssignmentsManagementViewProps {
  userRole: string;
  token: string;
  onCreateClick: () => void;
  refreshTrigger?: number;
  headingTitle?: string;
  headingSubtitle?: string;
  onOpenSubmissions?: (assignmentId: number, title: string) => void;
}

export function AssignmentsManagementView({
  userRole,
  token,
  onCreateClick,
  refreshTrigger = 0,
  headingTitle = "Coursework & Assignment Manager",
  headingSubtitle = "Configure institutional assignments, activate or pause submissions, and inspect turn-in analytics",
  onOpenSubmissions,
}: AssignmentsManagementViewProps) {
  const [assignments, setAssignments] = useState<AssignmentRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [searchQuery, setSearchQuery] = useState("");
  const [filterStatus, setFilterStatus] = useState("all");
  const [feedback, setFeedback] = useState<{ text: string; type: "success" | "error" } | null>(null);
  const [busyKey, setBusyKey] = useState<string | null>(null);

  const [analyticsAssignmentId, setAnalyticsAssignmentId] = useState<number | null>(null);
  const [analyticsAssignmentTitle, setAnalyticsAssignmentTitle] = useState("");

  const fetchAssignments = async () => {
    try {
      setLoading(true);
      const res = await api.get("/assignments", {
        headers: token ? { Authorization: `Bearer ${token}` } : undefined,
      });
      setAssignments(Array.isArray(res.data) ? res.data : []);
    } catch (e: any) {
      console.error("Failed to fetch assignments:", e);
      setFeedback({
        text: e.response?.data?.detail || "Failed to load assignments.",
        type: "error",
      });
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (token) {
      fetchAssignments();
    }
  }, [token, refreshTrigger]);

  const handleStatusChange = async (assignmentId: number, newStatus: string) => {
    setFeedback(null);
    setBusyKey(`status-${assignmentId}`);
    try {
      const res = await api.patch(
        `/assignments/${assignmentId}/status`,
        { status: newStatus },
        { headers: token ? { Authorization: `Bearer ${token}` } : undefined }
      );
      setAssignments((prev) =>
        prev.map((a) => (a.id === assignmentId ? { ...a, status: newStatus } : a))
      );
      setFeedback({
        text: res.data?.message || `Assignment status updated to ${newStatus}.`,
        type: "success",
      });
    } catch (e: any) {
      setFeedback({
        text: e.response?.data?.detail || "Failed to update assignment status.",
        type: "error",
      });
    } finally {
      setBusyKey(null);
    }
  };

  const handleSectionToggle = async (assignmentId: number, sectionId: number, nextActive: boolean) => {
    setFeedback(null);
    setBusyKey(`sec-${assignmentId}-${sectionId}`);
    try {
      const res = await api.patch(
        `/assignments/${assignmentId}/sections/${sectionId}/availability`,
        { is_active: nextActive },
        { headers: token ? { Authorization: `Bearer ${token}` } : undefined }
      );
      setAssignments((prev) =>
        prev.map((a) => {
          if (a.id !== assignmentId) return a;
          const updatedSecs = (a.sections || []).map((sec) => {
            if (typeof sec === "string") return sec;
            return sec.id === sectionId ? { ...sec, is_active: nextActive } : sec;
          });
          return { ...a, sections: updatedSecs };
        })
      );
      setFeedback({
        text: res.data?.message || `Section ${nextActive ? "activated" : "deactivated"}.`,
        type: "success",
      });
    } catch (e: any) {
      setFeedback({
        text: e.response?.data?.detail || "Failed to update section availability.",
        type: "error",
      });
    } finally {
      setBusyKey(null);
    }
  };

  const filtered = assignments.filter((a) => {
    const matchesSearch =
      (a.title && a.title.toLowerCase().includes(searchQuery.toLowerCase())) ||
      (a.subject && a.subject.toLowerCase().includes(searchQuery.toLowerCase()));
    const matchesStatus = filterStatus === "all" ? true : a.status.toLowerCase() === filterStatus.toLowerCase();
    return matchesSearch && matchesStatus;
  });

  return (
    <div className="space-y-6">
      {/* Top Controls Header */}
      <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between gap-4">
        <div>
          <h2 className="text-xl font-bold text-foreground">{headingTitle}</h2>
          <p className="text-xs text-muted-foreground mt-0.5">
            {headingSubtitle}
          </p>
        </div>

        <button
          onClick={onCreateClick}
          className="px-4 py-2 bg-primary hover:bg-primary/90 text-primary-foreground text-xs sm:text-sm font-semibold rounded-xl shadow-md transition-all flex items-center gap-2"
        >
          <Plus className="w-4 h-4" />
          <span>Create Assignment</span>
        </button>
      </div>

      {/* Inline Feedback Banner */}
      {feedback && (
        <div
          className={`flex items-center justify-between gap-3 px-4 py-3 rounded-xl text-xs font-semibold border ${
            feedback.type === "success"
              ? "bg-emerald-500/10 text-emerald-700 dark:text-emerald-300 border-emerald-500/20"
              : "bg-rose-500/10 text-rose-600 dark:text-rose-400 border-rose-500/20"
          }`}
        >
          <div className="flex items-center gap-2">
            {feedback.type === "success" ? (
              <CheckCircle2 className="w-4 h-4 shrink-0" />
            ) : (
              <AlertCircle className="w-4 h-4 shrink-0" />
            )}
            <span>{feedback.text}</span>
          </div>
          <button
            onClick={() => setFeedback(null)}
            className="text-[11px] underline opacity-80 hover:opacity-100"
          >
            Dismiss
          </button>
        </div>
      )}

      {/* Filter and Search Bar */}
      <div className="flex flex-col sm:flex-row items-stretch sm:items-center justify-between gap-3 p-3 rounded-2xl bg-card border border-border">
        <div className="relative flex-1">
          <Search className="w-4 h-4 absolute left-3.5 top-1/2 -translate-y-1/2 text-muted-foreground" />
          <input
            type="text"
            placeholder="Search assignments by title or course code..."
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            className="w-full pl-9 pr-4 py-1.5 text-xs rounded-xl bg-background border border-border text-foreground focus:outline-none focus:ring-2 focus:ring-primary/20"
          />
        </div>

        <div className="flex items-center gap-2">
          <Filter className="w-3.5 h-3.5 text-muted-foreground" />
          <select
            value={filterStatus}
            onChange={(e) => setFilterStatus(e.target.value)}
            className="px-3 py-1.5 text-xs rounded-xl bg-background border border-border text-foreground focus:outline-none"
          >
            <option value="all">All Statuses</option>
            <option value="active">Active</option>
            <option value="published">Published</option>
            <option value="scheduled">Scheduled</option>
            <option value="closed">Closed</option>
            <option value="draft">Draft</option>
            <option value="archived">Archived</option>
          </select>
        </div>
      </div>

      {/* Assignments List */}
      {loading ? (
        <div className="py-12 flex flex-col items-center justify-center gap-2 text-muted-foreground">
          <div className="w-6 h-6 border-2 border-primary/30 border-t-primary rounded-full animate-spin" />
          <span className="text-xs">Loading assignments...</span>
        </div>
      ) : filtered.length === 0 ? (
        <div className="p-8 rounded-2xl bg-card border border-border text-center space-y-3">
          <BookOpen className="w-10 h-10 text-muted-foreground mx-auto opacity-50" />
          <h3 className="text-sm font-semibold text-foreground">No Assignments Found</h3>
          <p className="text-xs text-muted-foreground max-w-sm mx-auto">
            {searchQuery
              ? "No assignments matched your search filter."
              : "No coursework assignments have been created yet. Click 'Create Assignment' to publish your first one."}
          </p>
          {!searchQuery && (
            <button
              onClick={onCreateClick}
              className="px-4 py-2 bg-primary text-primary-foreground text-xs font-semibold rounded-xl inline-flex items-center gap-1.5 shadow"
            >
              <Plus className="w-3.5 h-3.5" />
              <span>Create Assignment Now</span>
            </button>
          )}
        </div>
      ) : (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {filtered.map((assign) => {
            const isGloballyActive = ["Active", "Published", "Scheduled"].includes(assign.status);
            const canManageGlobal =
              typeof assign.can_manage_status === "boolean"
                ? assign.can_manage_status
                : userRole === "admin";
            const manageableSecIds = assign.manageable_section_ids || [];
            const eligible = assign.eligible_students_count ?? assign.eligible_students ?? 0;
            const pending = assign.pending_submissions_count ?? assign.pending_count ?? 0;
            const late = assign.late_submissions_count ?? assign.late_count ?? 0;
            const flagged = assign.flagged_submissions_count ?? 0;
            const failedAnalysis = assign.analysis_failed_count ?? 0;
            const pendingAnalysis = assign.pending_analysis_count ?? 0;

            return (
              <div
                key={assign.id}
                className="p-5 rounded-2xl bg-card border border-border shadow-sm hover:border-primary/40 transition-all flex flex-col justify-between space-y-4"
              >
                {/* Card Header */}
                <div className="space-y-2">
                  <div className="flex items-start justify-between gap-2">
                    <div className="space-y-1 min-w-0">
                      <div className="flex items-center gap-2 flex-wrap">
                        <span className="px-2 py-0.5 rounded-md text-[10px] font-mono font-bold bg-muted text-foreground border border-border">
                          ID #{assign.id}
                        </span>
                        {assign.subject && (
                          <span className="px-2 py-0.5 rounded-full text-[11px] font-semibold bg-primary/10 text-primary border border-primary/20">
                            {assign.subject}
                          </span>
                        )}
                        <span className="px-2 py-0.5 rounded-full text-[11px] font-medium bg-muted text-muted-foreground">
                          {assign.category || "Coursework"}
                        </span>
                        <span
                          className={`px-2 py-0.5 rounded-full text-[10px] font-bold border ${
                            assign.status === "Active" || assign.status === "Published"
                              ? "bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 border-emerald-500/20"
                              : assign.status === "Scheduled"
                              ? "bg-blue-500/10 text-blue-600 dark:text-blue-400 border-blue-500/20"
                              : "bg-slate-500/10 text-slate-500 border-slate-500/20"
                          }`}
                        >
                          {assign.status}
                        </span>
                        {assign.needs_owner_review && (
                          <span className="px-2 py-0.5 rounded-full text-[10px] font-bold bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-500/30">
                            Unassigned Owner — Admin Review
                          </span>
                        )}
                        {!assign.needs_owner_review && assign.is_owner === false && userRole !== "admin" && (
                          <span className="px-2 py-0.5 rounded-full text-[10px] font-semibold bg-slate-500/10 text-slate-600 dark:text-slate-300 border border-slate-500/20">
                            Read-Only (Owned by {assign.creator_name || "Other Creator"})
                          </span>
                        )}
                        {(failedAnalysis > 0 || pendingAnalysis > 0) && (
                          <span className="px-2 py-0.5 rounded-full text-[10px] font-bold bg-amber-500/10 text-amber-600 dark:text-amber-400 border border-amber-500/20">
                            {failedAnalysis > 0 ? `${failedAnalysis} Analysis Failed` : `${pendingAnalysis} Pending Analysis`}
                          </span>
                        )}
                      </div>
                      <h3 className="text-base font-bold text-foreground truncate" title={assign.title}>
                        {assign.title}
                      </h3>
                      {assign.description && (
                        <p className="text-xs text-muted-foreground line-clamp-2" title={assign.description}>
                          {assign.description}
                        </p>
                      )}
                    </div>
                  </div>

                  {/* Scoped Sections with per-section availability controls */}
                  {assign.sections && assign.sections.length > 0 && (
                    <div className="flex items-center gap-1.5 flex-wrap pt-1">
                      <span className="text-[11px] font-medium text-muted-foreground">Sections:</span>
                      {assign.sections.map((rawSec, idx) => {
                        const sec: SectionAllocation =
                          typeof rawSec === "string"
                            ? { id: idx, name: rawSec, is_active: true }
                            : rawSec;
                        const secActive = sec.is_active !== false;
                        const canToggleSec =
                          typeof rawSec !== "string" &&
                          (canManageGlobal || manageableSecIds.includes(sec.id));
                        const secBusy = busyKey === `sec-${assign.id}-${sec.id}`;

                        if (canToggleSec) {
                          return (
                            <button
                              key={sec.id}
                              type="button"
                              disabled={secBusy}
                              onClick={() => handleSectionToggle(assign.id, sec.id, !secActive)}
                              title={`Click to ${secActive ? "pause" : "activate"} submissions for ${sec.name}`}
                              className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[11px] font-mono font-semibold border transition disabled:opacity-50 ${
                                secActive
                                  ? "bg-emerald-500/10 text-emerald-700 dark:text-emerald-300 border-emerald-500/30 hover:bg-emerald-500/20"
                                  : "bg-rose-500/10 text-rose-600 dark:text-rose-400 border-rose-500/30 hover:bg-rose-500/20"
                              }`}
                            >
                              <Power className="w-2.5 h-2.5" />
                              <span>{sec.name}</span>
                              <span className="text-[9px] uppercase font-sans">
                                ({secActive ? "On" : "Off"})
                              </span>
                            </button>
                          );
                        }

                        return (
                          <span
                            key={sec.id}
                            className={`px-2 py-0.5 rounded-md text-[11px] font-mono font-medium border ${
                              secActive
                                ? "bg-muted text-foreground border-border"
                                : "bg-rose-500/10 text-rose-600 dark:text-rose-400 border-rose-500/20"
                            }`}
                          >
                            {sec.name} {!secActive && "(Paused)"}
                          </span>
                        );
                      })}
                    </div>
                  )}

                  {/* Schedule Metadata */}
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-1.5 pt-1 text-[11px] text-muted-foreground">
                    <div className="flex items-center gap-1">
                      <Clock className="w-3 h-3 text-blue-500 shrink-0" />
                      <span className="truncate">Created: {formatIST(assign.created_at)}</span>
                    </div>
                    <div className="flex items-center gap-1">
                      <CheckCircle2 className="w-3 h-3 text-primary shrink-0" />
                      <span className="truncate font-semibold text-foreground">Max Marks: {assign.max_marks}</span>
                    </div>
                    <div className="flex items-center gap-1">
                      <Clock className="w-3 h-3 text-emerald-500 shrink-0" />
                      <span className="truncate">Starts: {formatIST(assign.start_date)}</span>
                    </div>
                    <div className="flex items-center gap-1">
                      <Calendar className="w-3 h-3 text-rose-500 shrink-0" />
                      <span className="truncate">Due: {formatIST(assign.due_date)}</span>
                    </div>
                    <div className="sm:col-span-2 text-[11px]">
                      Late Submissions:{" "}
                      <span className={assign.allow_late_submissions ? "text-amber-600 dark:text-amber-400 font-semibold" : "font-medium"}>
                        {assign.allow_late_submissions
                          ? `Allowed${assign.late_deadline ? ` until ${formatIST(assign.late_deadline)}` : ""}`
                          : "Disabled"}
                      </span>
                    </div>
                  </div>
                </div>

                {/* Deadline & Urgency Display */}
                <div className="pt-2 border-t border-border/60">
                  <DeadlineCountdown
                    dueDate={assign.due_date}
                    startDate={assign.start_date}
                    allowLateSubmissions={assign.allow_late_submissions}
                    lateDeadline={assign.late_deadline || undefined}
                    isDeactivated={!isGloballyActive}
                  />
                </div>

                {/* Cohort Progress / Stats */}
                <div className="space-y-2">
                  <div className="grid grid-cols-4 gap-2 p-3 rounded-xl bg-muted/30 border border-border/50 text-center text-xs">
                    <div>
                      <span className="text-[10px] text-muted-foreground uppercase block">Assigned</span>
                      <span className="font-bold text-foreground">{eligible}</span>
                    </div>
                    <div>
                      <span className="text-[10px] text-muted-foreground uppercase block">Received</span>
                      <span className="font-bold text-primary">
                        {assign.total_submissions_received ?? assign.submissions_count ?? 0}
                      </span>
                    </div>
                    <div>
                      <span className="text-[10px] text-muted-foreground uppercase block">Pending Eval</span>
                      <span className="font-bold text-amber-500">
                        {assign.pending_evaluations_count ??
                          Math.max(0, (assign.submissions_count ?? 0) - (assign.evaluated_submissions_count ?? assign.evaluated_count ?? 0))}
                      </span>
                    </div>
                    <div>
                      <span className="text-[10px] text-muted-foreground uppercase block">Evaluated</span>
                      <span className="font-bold text-emerald-500">
                        {assign.evaluated_submissions_count ?? assign.evaluated_count ?? 0}
                      </span>
                    </div>
                  </div>
                  {(late > 0 || flagged > 0 || pending > 0) && (
                    <div className="flex items-center gap-2 flex-wrap text-[10px] font-semibold px-1">
                      <span className="text-muted-foreground">Not submitted: {pending}</span>
                      {late > 0 && <span className="text-orange-600 dark:text-orange-400">· Late: {late}</span>}
                      {flagged > 0 && <span className="text-rose-600 dark:text-rose-400">· Flagged: {flagged}</span>}
                    </div>
                  )}
                </div>

                {/* Card Footer Actions */}
                <div className="flex flex-wrap items-center justify-between pt-2 border-t border-border gap-2">
                  <div className="flex items-center gap-2 flex-wrap">
                    {onOpenSubmissions && (
                      <button
                        type="button"
                        onClick={() => onOpenSubmissions(assign.id, assign.title)}
                        className="px-3 py-1.5 bg-primary/10 hover:bg-primary/20 text-primary border border-primary/20 text-xs font-semibold rounded-lg flex items-center gap-1.5 transition"
                      >
                        <Users className="w-3.5 h-3.5" />
                        <span>Open Submissions</span>
                      </button>
                    )}
                    <button
                      onClick={() => {
                        setAnalyticsAssignmentId(assign.id);
                        setAnalyticsAssignmentTitle(assign.title);
                      }}
                      className="px-3 py-1.5 bg-muted hover:bg-muted/80 text-foreground text-xs font-semibold rounded-lg flex items-center gap-1.5 transition"
                    >
                      <BarChart3 className="w-3.5 h-3.5 text-primary" />
                      <span>View Analytics</span>
                    </button>
                  </div>

                  {canManageGlobal ? (
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        disabled={busyKey === `status-${assign.id}`}
                        onClick={() =>
                          handleStatusChange(assign.id, isGloballyActive ? "Closed" : "Active")
                        }
                        className={`px-2.5 py-1.5 rounded-lg text-[11px] font-bold flex items-center gap-1 border transition disabled:opacity-50 ${
                          isGloballyActive
                            ? "bg-rose-500/10 text-rose-600 dark:text-rose-400 border-rose-500/30 hover:bg-rose-500/20"
                            : "bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 border-emerald-500/30 hover:bg-emerald-500/20"
                        }`}
                      >
                        <Power className="w-3 h-3" />
                        <span>{isGloballyActive ? "Deactivate" : "Activate"}</span>
                      </button>

                      <select
                        value={assign.status}
                        disabled={busyKey === `status-${assign.id}`}
                        onChange={(e) => handleStatusChange(assign.id, e.target.value)}
                        className="px-2 py-1 text-[11px] rounded-lg bg-background border border-border text-foreground focus:outline-none disabled:opacity-50"
                      >
                        <option value="Active">Active</option>
                        <option value="Published">Published</option>
                        <option value="Scheduled">Scheduled</option>
                        <option value="Closed">Closed</option>
                        <option value="Draft">Draft</option>
                        <option value="Archived">Archived</option>
                      </select>
                    </div>
                  ) : (
                    <span className="text-[10px] text-muted-foreground italic">
                      {assign.needs_owner_review
                        ? "Awaiting Administrator ownership review"
                        : "Read-only — owned by creator"}
                    </span>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}

      {/* Analytics Modal */}
      {analyticsAssignmentId && (
        <AssignmentAnalyticsModal
          isOpen={true}
          assignmentId={analyticsAssignmentId}
          assignmentTitle={analyticsAssignmentTitle}
          onClose={() => setAnalyticsAssignmentId(null)}
          token={token}
        />
      )}
    </div>
  );
}
