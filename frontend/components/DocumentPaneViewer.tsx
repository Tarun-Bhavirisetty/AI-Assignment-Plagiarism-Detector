"use client";

import React, { useState, useEffect, useRef, useCallback } from "react";
import {
  ChevronLeft,
  ChevronRight,
  ZoomIn,
  ZoomOut,
  Maximize2,
  Minimize2,
  Download,
  Loader2,
  AlertTriangle,
  CheckCircle,
  FileText,
  Scan,
  Columns,
  Info,
  RefreshCw,
} from "lucide-react";
import api from "@/lib/api";

interface HighlightChunk {
  text: string;
  color?: string;
}

interface PageDimension {
  page: number;
  width: number;
  height: number;
}

interface PageInfoResponse {
  upload_id: number;
  file_name: string;
  file_type?: string;
  format: "pdf" | "docx" | "txt" | "image" | "unsupported";
  total_pages: number;
  dimensions: PageDimension[];
  highlighting_supported: boolean;
  highlighting_applied?: boolean;
  highlight_count: number;
  notice?: string | null;
}

export interface DocumentPaneViewerProps {
  roleLabel: string;
  roleAccent?: "blue" | "emerald";
  uploadId: number | null;
  comparisonUploadId: number;
  targetType: "uploaded" | "matched";
  fileName?: string | null;
  studentName?: string | null;
  sectionName?: string | null;
  assignmentTitle?: string | null;
  uploadTime?: string | null;
  highlightedChunks?: HighlightChunk[];
  emptyStateTitle?: string;
  emptyStateDescription?: string;
  emptyStateVariant?: "clean" | "warning";
  requestedPage?: number | null;
  requestedPageNonce?: number;
  scrollContainerRef?: React.RefObject<HTMLDivElement>;
  onPaneScroll?: () => void;
}

export default function DocumentPaneViewer({
  roleLabel,
  roleAccent = "blue",
  uploadId,
  comparisonUploadId,
  targetType,
  fileName,
  studentName,
  sectionName,
  assignmentTitle,
  uploadTime,
  highlightedChunks = [],
  emptyStateTitle = "No Document Linked",
  emptyStateDescription = "No matching reference document is linked to this submission.",
  emptyStateVariant = "clean",
  requestedPage,
  requestedPageNonce = 0,
  scrollContainerRef,
  onPaneScroll,
}: DocumentPaneViewerProps) {
  const internalScrollRef = useRef<HTMLDivElement>(null);
  const containerRef = scrollContainerRef || internalScrollRef;

  const [info, setInfo] = useState<PageInfoResponse | null>(null);
  const [infoLoading, setInfoLoading] = useState(false);
  const [infoError, setInfoError] = useState<string | null>(null);
  const [reloadCounter, setReloadCounter] = useState(0);

  // Independent navigation & zoom state
  const [currentPage, setCurrentPage] = useState(1);
  const [pageInput, setPageInput] = useState("1");
  const [zoom, setZoom] = useState(1.0); // 1.0 = 100% of fit-width base
  const [fitMode, setFitMode] = useState<"width" | "page" | "manual">("width");
  const [viewMode, setViewMode] = useState<"pages" | "native">("pages");
  const [isFullscreen, setIsFullscreen] = useState(false);

  // Rendered page image state + bounded blob URL cache
  const [pageImgUrl, setPageImgUrl] = useState<string | null>(null);
  const [pageLoading, setPageLoading] = useState(false);
  const [pageError, setPageError] = useState<string | null>(null);
  const pageCacheRef = useRef<Map<string, string>>(new Map());

  // Native PDF / Image / Extracted text states
  const [nativePdfUrl, setNativePdfUrl] = useState<string | null>(null);
  const [nativeLoading, setNativeLoading] = useState(false);
  const [nativeError, setNativeError] = useState<string | null>(null);
  const [imageUrl, setImageUrl] = useState<string | null>(null);
  const [imageLoading, setImageLoading] = useState(false);
  const [fallbackText, setFallbackText] = useState<string | null>(null);
  const [textLoading, setTextLoading] = useState(false);

  const [containerWidth, setContainerWidth] = useState(600);
  const [containerHeight, setContainerHeight] = useState(500);

  const clearBlobCaches = useCallback(() => {
    pageCacheRef.current.forEach((url) => URL.revokeObjectURL(url));
    pageCacheRef.current.clear();
  }, []);

  // Track pane container size for accurate Fit to Width / Fit to Page
  useEffect(() => {
    const el = containerRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver((entries) => {
      for (const entry of entries) {
        if (entry.contentRect.width > 0) setContainerWidth(entry.contentRect.width);
        if (entry.contentRect.height > 0) setContainerHeight(entry.contentRect.height);
      }
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [containerRef, isFullscreen, info]);

  // ESC closes fullscreen for this pane
  useEffect(() => {
    if (!isFullscreen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        setIsFullscreen(false);
      }
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [isFullscreen]);

  // Reset & fetch page metadata when document identity changes
  useEffect(() => {
    clearBlobCaches();
    setInfo(null);
    setInfoError(null);
    setCurrentPage(1);
    setPageInput("1");
    setZoom(1.0);
    setFitMode("width");
    setViewMode("pages");
    setPageImgUrl(null);
    setPageError(null);
    setNativePdfUrl((prev) => {
      if (prev) URL.revokeObjectURL(prev);
      return null;
    });
    setNativeError(null);
    setImageUrl((prev) => {
      if (prev) URL.revokeObjectURL(prev);
      return null;
    });
    setFallbackText(null);

    if (!uploadId) {
      setInfoLoading(false);
      return;
    }

    let cancelled = false;
    setInfoLoading(true);
    api
      .get<PageInfoResponse>(`/documents/${uploadId}/pages`, {
        params: {
          comparison_upload_id: comparisonUploadId,
          target_type: targetType,
        },
      })
      .then((res) => {
        if (cancelled) return;
        setInfo(res.data);
      })
      .catch((err) => {
        if (cancelled) return;
        const msg =
          err.response?.data?.detail ||
          (err.response?.status === 403
            ? "You are not authorized to view this document."
            : err.response?.status === 404
            ? "Document file could not be found in storage."
            : err.response?.status === 422
            ? "Document appears corrupted or unreadable."
            : err.message || "Failed to load document preview.");
        setInfoError(String(msg));
      })
      .finally(() => {
        if (!cancelled) setInfoLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [uploadId, comparisonUploadId, targetType, reloadCounter, clearBlobCaches]);

  // Cleanup all blob URLs strictly on unmount
  useEffect(() => {
    return () => {
      clearBlobCaches();
    };
  }, [clearBlobCaches]);

  // Handle explicit jump request from Evidence Navigator
  useEffect(() => {
    if (!requestedPage || !info || info.format !== "pdf") return;
    const clamped = Math.min(Math.max(1, requestedPage), info.total_pages || 1);
    setCurrentPage(clamped);
    setPageInput(String(clamped));
  }, [requestedPage, requestedPageNonce, info]);

  // Render requested PDF page PNG on demand (cached per pane)
  useEffect(() => {
    if (!uploadId || !info || info.format !== "pdf" || viewMode !== "pages") return;
    const safePage = Math.min(Math.max(1, currentPage), info.total_pages || 1);
    const cacheKey = `${uploadId}:${comparisonUploadId}:${targetType}:${safePage}`;
    const cached = pageCacheRef.current.get(cacheKey);
    if (cached) {
      setPageImgUrl(cached);
      setPageError(null);
      setPageLoading(false);
      return;
    }

    let cancelled = false;
    setPageLoading(true);
    setPageError(null);
    api
      .get(`/documents/${uploadId}/page/${safePage}`, {
        params: {
          comparison_upload_id: comparisonUploadId,
          target_type: targetType,
          scale: 1.75,
        },
        responseType: "blob",
      })
      .then((res) => {
        if (cancelled) return;
        const url = URL.createObjectURL(new Blob([res.data], { type: "image/png" }));
        // Keep cache bounded to 12 pages per pane
        if (pageCacheRef.current.size >= 12) {
          const firstKey = pageCacheRef.current.keys().next().value;
          if (firstKey) {
            const old = pageCacheRef.current.get(firstKey);
            if (old) URL.revokeObjectURL(old);
            pageCacheRef.current.delete(firstKey);
          }
        }
        pageCacheRef.current.set(cacheKey, url);
        setPageImgUrl(url);
      })
      .catch((err) => {
        if (cancelled) return;
        setPageError(err.response?.data?.detail || "Failed to render PDF page.");
      })
      .finally(() => {
        if (!cancelled) setPageLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [uploadId, comparisonUploadId, targetType, info, currentPage, viewMode]);

  // Load Native PDF blob URL ONLY when user switches to 'native' view mode
  useEffect(() => {
    if (!uploadId || !info || info.format !== "pdf" || viewMode !== "native") return;
    if (nativePdfUrl) return;

    let cancelled = false;
    let createdUrl: string | null = null;
    setNativeLoading(true);
    setNativeError(null);

    api
      .get(`/admin/download/highlighted/${comparisonUploadId}`, {
        params: { type: targetType },
        responseType: "blob",
      })
      .then((res) => {
        if (cancelled) return;
        createdUrl = URL.createObjectURL(new Blob([res.data], { type: "application/pdf" }));
        setNativePdfUrl(createdUrl);
      })
      .catch((err) => {
        if (cancelled) return;
        setNativeError(err.response?.data?.detail || "Failed to load native PDF view.");
      })
      .finally(() => {
        if (!cancelled) setNativeLoading(false);
      });

    return () => {
      cancelled = true;
      // Only revoke if this request created a URL that never got stored in state
      if (createdUrl && createdUrl !== nativePdfUrl) {
        URL.revokeObjectURL(createdUrl);
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [uploadId, info, viewMode, comparisonUploadId, targetType]);

  // Revoke nativePdfUrl on unmount / doc change
  useEffect(() => {
    return () => {
      if (nativePdfUrl) URL.revokeObjectURL(nativePdfUrl);
    };
  }, [nativePdfUrl]);

  // Load actual image asset when format === 'image'
  useEffect(() => {
    if (!uploadId || !info || info.format !== "image") return;
    let cancelled = false;
    let createdUrl: string | null = null;
    setImageLoading(true);
    api
      .get(`/admin/download/${uploadId}`, { responseType: "blob" })
      .then((res) => {
        if (cancelled) return;
        createdUrl = URL.createObjectURL(new Blob([res.data], { type: info.file_type || "image/png" }));
        setImageUrl(createdUrl);
      })
      .catch((err) => {
        if (cancelled) return;
        setInfoError(err.response?.data?.detail || "Failed to load image preview.");
      })
      .finally(() => {
        if (!cancelled) setImageLoading(false);
      });

    return () => {
      cancelled = true;
      if (createdUrl) URL.revokeObjectURL(createdUrl);
    };
  }, [uploadId, info]);

  // Load plain extracted text fallback for DOCX/TXT when no highlightedChunks exist
  useEffect(() => {
    if (!uploadId || !info || !["docx", "txt"].includes(info.format)) return;
    if (highlightedChunks && highlightedChunks.length > 0) return;

    let cancelled = false;
    setTextLoading(true);
    api
      .get(`/admin/uploads/${uploadId}/text`)
      .then((res) => {
        if (!cancelled) setFallbackText(res.data?.extracted_text || "");
      })
      .catch((err) => {
        if (!cancelled) setInfoError(err.response?.data?.detail || "Failed to load text content.");
      })
      .finally(() => {
        if (!cancelled) setTextLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [uploadId, info, highlightedChunks]);

  const handleDownload = async (highlighted = false) => {
    if (!uploadId) return;
    try {
      const endpoint = highlighted
        ? `/admin/download/highlighted/${comparisonUploadId}`
        : `/admin/download/${uploadId}`;
      const res = await api.get(endpoint, {
        params: highlighted ? { type: targetType } : undefined,
        responseType: "blob",
      });
      const url = URL.createObjectURL(new Blob([res.data]));
      const link = document.createElement("a");
      link.href = url;
      const dlName = highlighted
        ? `highlighted_${fileName || info?.file_name || "document.pdf"}`
        : fileName || info?.file_name || "document";
      link.setAttribute("download", dlName);
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (err: any) {
      alert(err.response?.data?.detail || "Download failed.");
    }
  };

  const goToPage = (target: number) => {
    if (!info) return;
    const clamped = Math.min(Math.max(1, Math.floor(target)), info.total_pages || 1);
    setCurrentPage(clamped);
    setPageInput(String(clamped));
  };

  const handleZoomOut = () => {
    setFitMode("manual");
    setZoom((z) => Math.max(0.5, Math.round((z - 0.15) * 100) / 100));
  };

  const handleZoomIn = () => {
    setFitMode("manual");
    setZoom((z) => Math.min(3.0, Math.round((z + 0.15) * 100) / 100));
  };

  // Compute rendered image pixel dimensions for Fit to Width / Fit to Page / Manual Zoom
  const pageDim = info?.dimensions?.find((d) => d.page === currentPage) || { page: 1, width: 595, height: 842 };
  const availW = Math.max(240, containerWidth - 32);
  const availH = Math.max(240, containerHeight - 32);
  let computedWidthPx = availW * zoom;
  if (fitMode === "page" && pageDim.height > 0 && pageDim.width > 0) {
    const scaleW = availW / pageDim.width;
    const scaleH = availH / pageDim.height;
    const fitScale = Math.min(scaleW, scaleH);
    computedWidthPx = Math.max(200, pageDim.width * fitScale);
  } else if (fitMode === "width") {
    computedWidthPx = availW;
  }

  const accentBadge =
    roleAccent === "emerald"
      ? "bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 border-emerald-500/20"
      : "bg-primary/10 text-primary border-primary/20";

  const totalPages = info?.total_pages || 1;
  const isPdf = info?.format === "pdf";
  const displayFileName = fileName || info?.file_name || "Document";

  const wrapperClass = isFullscreen
    ? "fixed inset-0 z-[70] bg-card flex flex-col overflow-hidden shadow-2xl"
    : "flex-1 min-w-0 flex flex-col overflow-hidden border-r last:border-r-0 border-border";

  return (
    <div className={wrapperClass}>
      {/* Pane Metadata Header */}
      <div className="px-4 py-2.5 border-b border-border bg-muted/40 flex justify-between items-start gap-2 shrink-0">
        <div className="min-w-0 space-y-0.5">
          <div className="flex items-center gap-1.5 flex-wrap">
            <span className="text-muted-foreground text-[11px] uppercase font-bold tracking-wide">
              {roleLabel}:
            </span>
            {studentName ? (
              <span className={`font-bold text-xs ${roleAccent === "emerald" ? "text-emerald-600 dark:text-emerald-400" : "text-primary"}`}>
                {studentName}
              </span>
            ) : (
              <span className="font-semibold text-xs text-muted-foreground italic">
                {uploadId ? "Authorized Document" : "No Match Found"}
              </span>
            )}
            {sectionName && (
              <span className={`px-2 py-0.5 rounded-full text-[10px] font-semibold border ${accentBadge}`}>
                {sectionName}
              </span>
            )}
            {info?.format && (
              <span className="px-1.5 py-0.5 rounded bg-muted text-muted-foreground text-[10px] font-mono uppercase border border-border">
                {info.format}
              </span>
            )}
          </div>
          {uploadId && (
            <p className="text-xs text-foreground font-medium truncate" title={displayFileName}>
              {displayFileName}
            </p>
          )}
          <div className="flex items-center gap-2 text-[11px] text-muted-foreground flex-wrap">
            {assignmentTitle && assignmentTitle !== "N/A" && (
              <span className="truncate max-w-[200px]" title={assignmentTitle}>
                {assignmentTitle}
              </span>
            )}
            {uploadTime && (
              <>
                {assignmentTitle && assignmentTitle !== "N/A" && <span>•</span>}
                <span>{uploadTime}</span>
              </>
            )}
          </div>
        </div>

        {uploadId && (
          <div className="flex items-center gap-1.5 shrink-0">
            {isPdf && info?.highlighting_applied && (
              <button
                type="button"
                onClick={() => handleDownload(true)}
                className="px-2 py-1 bg-primary/10 hover:bg-primary/20 text-[11px] font-semibold text-primary rounded-lg border border-primary/20 flex items-center gap-1 transition-colors"
                title="Download highlighted PDF copy"
              >
                <Download className="w-3 h-3" />
                <span className="hidden sm:inline">Highlighted</span>
              </button>
            )}
            <button
              type="button"
              onClick={() => handleDownload(false)}
              className="px-2 py-1 bg-card hover:bg-muted text-[11px] font-semibold text-foreground rounded-lg border border-border flex items-center gap-1 transition-colors shadow-sm"
              title="Download original file"
            >
              <Download className="w-3 h-3" />
              <span className="hidden sm:inline">Download</span>
            </button>
          </div>
        )}
      </div>

      {/* Independent Toolbar */}
      {uploadId && info && !infoError && (
        <div className="px-3 py-1.5 border-b border-border bg-card flex flex-wrap items-center justify-between gap-2 text-[11px] shrink-0">
          {/* Page Navigation (PDFs) */}
          <div className="flex items-center gap-1">
            {isPdf && viewMode === "pages" ? (
              <>
                <button
                  type="button"
                  onClick={() => goToPage(currentPage - 1)}
                  disabled={currentPage <= 1}
                  className="p-1 rounded border border-border hover:bg-muted disabled:opacity-30"
                  title="Previous page"
                >
                  <ChevronLeft className="w-3.5 h-3.5" />
                </button>
                <input
                  type="number"
                  min={1}
                  max={totalPages}
                  value={pageInput}
                  onChange={(e) => setPageInput(e.target.value)}
                  onBlur={() => goToPage(parseInt(pageInput, 10) || currentPage)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") goToPage(parseInt(pageInput, 10) || currentPage);
                  }}
                  className="w-11 px-1 py-0.5 text-center rounded border border-border bg-background text-foreground font-mono"
                  aria-label={`${roleLabel} page number`}
                />
                <span className="text-muted-foreground font-mono px-0.5">/ {totalPages}</span>
                <button
                  type="button"
                  onClick={() => goToPage(currentPage + 1)}
                  disabled={currentPage >= totalPages}
                  className="p-1 rounded border border-border hover:bg-muted disabled:opacity-30"
                  title="Next page"
                >
                  <ChevronRight className="w-3.5 h-3.5" />
                </button>
              </>
            ) : (
              <span className="text-muted-foreground font-medium inline-flex items-center gap-1">
                <FileText className="w-3 h-3" />
                {isPdf ? `${totalPages} page(s)` : info.format.toUpperCase()}
              </span>
            )}
          </div>

          {/* Zoom + Fit + Mode + Fullscreen */}
          <div className="flex items-center gap-1 flex-wrap">
            {!(isPdf && viewMode === "native") && info.format !== "unsupported" && (
              <>
                <button
                  type="button"
                  onClick={handleZoomOut}
                  className="p-1 rounded border border-border hover:bg-muted"
                  title="Zoom out"
                >
                  <ZoomOut className="w-3.5 h-3.5" />
                </button>
                <span className="w-10 text-center font-mono text-muted-foreground">
                  {fitMode === "page" ? "Fit" : `${Math.round(zoom * 100)}%`}
                </span>
                <button
                  type="button"
                  onClick={handleZoomIn}
                  className="p-1 rounded border border-border hover:bg-muted"
                  title="Zoom in"
                >
                  <ZoomIn className="w-3.5 h-3.5" />
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setFitMode("width");
                    setZoom(1.0);
                  }}
                  className={`px-1.5 py-0.5 rounded border font-medium ${
                    fitMode === "width"
                      ? "bg-primary/10 text-primary border-primary/30"
                      : "border-border hover:bg-muted text-muted-foreground"
                  }`}
                  title="Fit to width"
                >
                  Width
                </button>
                {isPdf && (
                  <button
                    type="button"
                    onClick={() => setFitMode("page")}
                    className={`px-1.5 py-0.5 rounded border font-medium ${
                      fitMode === "page"
                        ? "bg-primary/10 text-primary border-primary/30"
                        : "border-border hover:bg-muted text-muted-foreground"
                    }`}
                    title="Fit to page"
                  >
                    Page
                  </button>
                )}
              </>
            )}

            {isPdf && (
              <button
                type="button"
                onClick={() => setViewMode((m) => (m === "pages" ? "native" : "pages"))}
                className="px-1.5 py-0.5 rounded border border-border hover:bg-muted text-muted-foreground font-medium inline-flex items-center gap-1"
                title={viewMode === "pages" ? "Switch to browser native PDF viewer" : "Switch to rendered page viewer"}
              >
                {viewMode === "pages" ? <Columns className="w-3 h-3" /> : <Scan className="w-3 h-3" />}
                <span className="hidden lg:inline">{viewMode === "pages" ? "Native PDF" : "Page View"}</span>
              </button>
            )}

            <button
              type="button"
              onClick={() => setIsFullscreen((f) => !f)}
              className="p-1 rounded border border-border hover:bg-muted text-foreground"
              title={isFullscreen ? "Exit fullscreen (Esc)" : "Fullscreen"}
            >
              {isFullscreen ? <Minimize2 className="w-3.5 h-3.5" /> : <Maximize2 className="w-3.5 h-3.5" />}
            </button>
          </div>
        </div>
      )}

      {/* Subtle Highlighting Notice Banner */}
      {uploadId && info?.notice && !infoError && (
        <div className="px-3 py-1.5 bg-amber-500/10 border-b border-amber-500/20 text-[11px] text-amber-700 dark:text-amber-300 flex items-center gap-1.5 shrink-0">
          <Info className="w-3.5 h-3.5 shrink-0" />
          <span>{info.notice}</span>
        </div>
      )}

      {/* Independent Scrollable Viewport */}
      <div
        ref={containerRef}
        onScroll={onPaneScroll}
        className="flex-1 overflow-auto bg-muted/20 p-3"
      >
        {!uploadId ? (
          <div className="flex flex-col h-full items-center justify-center text-muted-foreground space-y-2 p-6 text-center">
            {emptyStateVariant === "warning" ? (
              <AlertTriangle className="w-10 h-10 text-amber-500" />
            ) : (
              <CheckCircle className="w-10 h-10 text-emerald-500" />
            )}
            <p className="text-sm font-bold text-foreground">{emptyStateTitle}</p>
            <p className="text-xs max-w-xs text-muted-foreground">{emptyStateDescription}</p>
          </div>
        ) : infoLoading ? (
          <div className="flex flex-col h-full items-center justify-center text-muted-foreground gap-2">
            <Loader2 className="w-6 h-6 animate-spin text-primary" />
            <span className="text-xs">Loading {roleLabel.toLowerCase()}...</span>
          </div>
        ) : infoError ? (
          <div className="flex flex-col h-full items-center justify-center text-center p-6 space-y-3">
            <AlertTriangle className="w-9 h-9 text-destructive" />
            <p className="text-sm font-bold text-foreground">Unable to Load Document</p>
            <p className="text-xs text-muted-foreground max-w-sm">{infoError}</p>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => setReloadCounter((c) => c + 1)}
                className="px-3 py-1.5 bg-muted hover:bg-muted/80 rounded-lg border border-border text-xs font-semibold inline-flex items-center gap-1.5"
              >
                <RefreshCw className="w-3.5 h-3.5" /> Retry
              </button>
              <button
                type="button"
                onClick={() => handleDownload(false)}
                className="px-3 py-1.5 bg-primary/10 hover:bg-primary/20 text-primary rounded-lg border border-primary/20 text-xs font-semibold inline-flex items-center gap-1.5"
              >
                <Download className="w-3.5 h-3.5" /> Download Original
              </button>
            </div>
          </div>
        ) : info?.format === "pdf" ? (
          viewMode === "native" ? (
            nativeLoading ? (
              <div className="flex h-full items-center justify-center text-muted-foreground gap-2">
                <Loader2 className="w-5 h-5 animate-spin text-primary" />
                <span className="text-xs">Loading native PDF...</span>
              </div>
            ) : nativeError ? (
              <div className="flex flex-col h-full items-center justify-center text-center p-4 gap-2 text-xs text-destructive">
                <AlertTriangle className="w-6 h-6" />
                <span>{nativeError}</span>
                <button
                  type="button"
                  onClick={() => setViewMode("pages")}
                  className="px-3 py-1 rounded border border-border bg-card text-foreground font-semibold"
                >
                  Back to Rendered Page View
                </button>
              </div>
            ) : nativePdfUrl ? (
              <iframe
                src={`${nativePdfUrl}#page=${currentPage}`}
                className="w-full h-full min-h-[500px] rounded-xl border border-border bg-white"
                title={`${roleLabel} PDF Preview`}
              />
            ) : null
          ) : pageLoading ? (
            <div className="flex h-full min-h-[300px] items-center justify-center text-muted-foreground gap-2">
              <Loader2 className="w-5 h-5 animate-spin text-primary" />
              <span className="text-xs">Rendering page {currentPage} of {totalPages}...</span>
            </div>
          ) : pageError ? (
            <div className="flex flex-col h-full items-center justify-center text-center p-6 gap-2 text-xs text-destructive">
              <AlertTriangle className="w-6 h-6" />
              <span>{pageError}</span>
              <button
                type="button"
                onClick={() => setReloadCounter((c) => c + 1)}
                className="px-3 py-1 rounded border border-border bg-card text-foreground font-semibold"
              >
                Retry
              </button>
            </div>
          ) : pageImgUrl ? (
            <div className="flex flex-col items-center min-h-full">
              <img
                src={pageImgUrl}
                alt={`${displayFileName} — Page ${currentPage}`}
                style={{ width: `${Math.round(computedWidthPx)}px`, maxWidth: "none" }}
                className="rounded-lg shadow-md border border-border bg-white select-none"
                draggable={false}
              />
            </div>
          ) : null
        ) : info?.format === "image" ? (
          imageLoading ? (
            <div className="flex h-full items-center justify-center text-muted-foreground gap-2">
              <Loader2 className="w-5 h-5 animate-spin text-primary" />
              <span className="text-xs">Loading image...</span>
            </div>
          ) : imageUrl ? (
            <div className="flex items-start justify-center min-h-full">
              <img
                src={imageUrl}
                alt={displayFileName}
                style={{ width: `${Math.round(availW * zoom)}px`, maxWidth: "none" }}
                className="rounded-lg shadow-md border border-border bg-white"
              />
            </div>
          ) : null
        ) : info?.format === "docx" || info?.format === "txt" ? (
          highlightedChunks && highlightedChunks.length > 0 ? (
            <div
              className="bg-card border border-border p-6 rounded-xl min-h-full leading-relaxed text-foreground whitespace-pre-wrap shadow-sm"
              style={{ fontSize: `${Math.round(14 * zoom)}px` }}
            >
              {highlightedChunks.map((chunk, i) => (
                <span
                  key={i}
                  className={`mr-1 px-0.5 rounded transition-colors ${
                    chunk.color === "red"
                      ? "bg-red-500/20 text-red-700 dark:text-red-300 font-medium"
                      : chunk.color === "yellow"
                      ? "bg-yellow-500/20 text-yellow-700 dark:text-yellow-300"
                      : chunk.color === "orange"
                      ? "bg-orange-500/20 text-orange-700 dark:text-orange-300"
                      : "bg-transparent"
                  }`}
                >
                  {chunk.text}
                </span>
              ))}
            </div>
          ) : textLoading ? (
            <div className="flex h-full items-center justify-center text-muted-foreground gap-2">
              <Loader2 className="w-5 h-5 animate-spin text-primary" />
              <span className="text-xs">Extracting document text...</span>
            </div>
          ) : (
            <div
              className="bg-card border border-border p-6 rounded-xl min-h-full leading-relaxed text-foreground whitespace-pre-wrap shadow-sm"
              style={{ fontSize: `${Math.round(14 * zoom)}px` }}
            >
              {fallbackText && fallbackText.trim().length > 0
                ? fallbackText
                : "No extractable text content found in this document."}
            </div>
          )
        ) : (
          <div className="flex flex-col h-full items-center justify-center text-center p-6 space-y-3 text-muted-foreground">
            <FileText className="w-10 h-10 opacity-50" />
            <p className="text-sm font-bold text-foreground">Preview Unsupported for This Format</p>
            <p className="text-xs max-w-sm">
              Inline preview is not supported for {info?.file_type || "this file type"}. Use Download Original to inspect it locally.
            </p>
          </div>
        )}
      </div>
    </div>
  );
}
