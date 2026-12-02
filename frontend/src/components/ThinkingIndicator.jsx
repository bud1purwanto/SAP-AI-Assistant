import React, { useEffect, useRef, useState } from 'react';
import { advanceProgress, computeTargetPercent } from '../lib/progressLogic';
import {
  BookOpen,
  Check,
  ChevronDown,
  ChevronRight,
  Database,
  FileSearch,
  FileSpreadsheet,
  Loader2,
  Mail,
  RefreshCw,
  Server,
  Sparkles,
  Square,
} from 'lucide-react';
import { useLanguage } from '../hooks/useLanguage';

/**
 * Indikator progres jawaban AI berbasis checklist checkpoint per langkah
 * (gaya Antigravity / Claude): menampilkan seluruh rencana langkah sekaligus
 * dengan status selesai (centang), berjalan (animasi + durasi), dan menunggu (lingkaran).
 */

export const formatStepDuration = (ms) => {
  const safeMs = Math.max(0, Number(ms) || 0);
  if (safeMs < 1000) {
    return `${Math.max(0.1, safeMs / 1000).toFixed(1)}s`;
  }
  const totalSec = safeMs / 1000;
  if (totalSec < 10) {
    return `${totalSec.toFixed(1)}s`;
  }
  const wholeSec = Math.round(totalSec);
  if (wholeSec < 60) {
    return `${wholeSec}s`;
  }
  const mins = Math.floor(wholeSec / 60);
  const remSec = wholeSec % 60;
  return remSec > 0 ? `${mins}m ${remSec}s` : `${mins}m`;
};

const formatLiveSeconds = (ms) => {
  const wholeSec = Math.max(0, Math.floor((Number(ms) || 0) / 1000));
  if (wholeSec < 60) return `${wholeSec}s`;
  const mins = Math.floor(wholeSec / 60);
  const remSec = wholeSec % 60;
  return remSec > 0 ? `${mins}m ${remSec}s` : `${mins}m`;
};

const cleanLabelText = (text) => {
  if (!text) return '';
  return String(text).replace(/[….]+$/, '').trim();
};

const resolveContext = (progress, t) => {
  if (!progress) {
    return {
      Icon: Sparkles,
      context: t('thinking.service_ai'),
      isSpinning: false,
    };
  }

  const stage = progress.stage;
  const srv = (progress.server || '').toLowerCase();
  const label = (progress.label || '').toLowerCase();

  if (stage === 'connecting') {
    return {
      Icon: Loader2,
      context: t('thinking.connecting'),
      isSpinning: true,
    };
  }
  if (stage === 'reconnecting') {
    return {
      Icon: RefreshCw,
      context: t('thinking.reconnecting_hint'),
      isSpinning: true,
    };
  }
  if (stage === 'reading') {
    return {
      Icon: FileSearch,
      context: t('thinking.service_doc'),
      isSpinning: false,
    };
  }
  if (stage === 'investigating') {
    return {
      Icon: FileSearch,
      context: t('thinking.investigating'),
      isSpinning: false,
    };
  }
  if (stage === 'reviewing') {
    return {
      Icon: Sparkles,
      context: t('thinking.reviewing'),
      isSpinning: false,
    };
  }
  if (stage === 'building') {
    return {
      Icon: FileSpreadsheet,
      context: t('thinking.service_file'),
      isSpinning: false,
    };
  }
  if (stage === 'done') {
    return {
      Icon: Sparkles,
      context: t('thinking.done'),
      isSpinning: false,
    };
  }

  if (stage === 'tool') {
    if (srv === 'email' || label.includes('email') || label.includes('mail') || label.includes('pesan')) {
      return {
        Icon: Mail,
        context: t('thinking.service_email'),
        isSpinning: false,
      };
    }
    if (srv === 'rag' || label.includes('sop') || label.includes('dokumen') || label.includes('referensi') || label.includes('knowledge')) {
      return {
        Icon: BookOpen,
        context: t('thinking.service_rag'),
        isSpinning: false,
      };
    }
    if (srv === 'sql' || srv === 'database' || label.includes('database') || label.includes('basis data') || label.includes('kueri') || label.includes('query')) {
      return {
        Icon: Server,
        context: t('thinking.service_sql'),
        isSpinning: false,
      };
    }
    return {
      Icon: Database,
      context: t('thinking.service_sap'),
      isSpinning: false,
    };
  }

  return {
    Icon: Sparkles,
    context: t('thinking.service_ai'),
    isSpinning: false,
  };
};

const resolveFallbackLabel = (progress, t) => {
  const stageKeys = {
    connecting: 'thinking.connecting',
    reconnecting: 'thinking.reconnecting',
    reading: 'thinking.reading',
    thinking: 'thinking.thinking',
    tool: 'thinking.tool',
    investigating: 'thinking.investigating',
    reviewing: 'thinking.reviewing',
    building: 'thinking.building',
    done: 'thinking.done',
  };
  const key = stageKeys[progress?.stage];
  return key ? t(key) : t('thinking.processing');
};

const resolveStepText = (step, t, keepEllipsis = false) => {
  const raw = (step?.label || '').trim();
  const text = raw || resolveFallbackLabel(step, t);
  return keepEllipsis ? text : cleanLabelText(text);
};

const CheckpointRow = ({ step, t, nowMs = 0 }) => {
  const { Icon, context } = resolveContext(step, t);
  const status = step?.status || 'done';
  const isDone = status === 'done';
  const isRunning = status === 'running';
  const isPending = status === 'pending';

  const label = resolveStepText(step, t, isRunning);
  const liveElapsedMs = isRunning && step?.startedAt ? Math.max(0, nowMs - step.startedAt) : 0;
  const durationLabel = isDone && step.durationMs != null
    ? formatStepDuration(step.durationMs)
    : (isRunning && liveElapsedMs >= 1000 ? formatLiveSeconds(liveElapsedMs) : null);

  return (
    <div className="flex items-start justify-between gap-2.5 py-1.5 text-xs min-w-0">
      <div className="flex items-start gap-2.5 min-w-0 flex-1">
        {/* Status Icon: Centang (selesai), Spinner (berjalan), Lingkaran kosong (menunggu) */}
        {isDone ? (
          <span className="mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded-full bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
            <Check className="w-2.5 h-2.5 stroke-[2.5]" aria-hidden="true" />
          </span>
        ) : isRunning ? (
          <span className="mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center text-accent">
            <Loader2 className="w-3.5 h-3.5 animate-spin" aria-hidden="true" />
          </span>
        ) : (
          <span
            className="mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center"
            aria-hidden="true"
          >
            <span className="h-3.5 w-3.5 rounded-full border-[1.5px] border-content-subtle/45" />
          </span>
        )}

        <div className="min-w-0 flex-1 flex flex-wrap items-center gap-x-2 gap-y-1.5">
          <span
            className={`break-words [overflow-wrap:anywhere] leading-snug ${
              isRunning
                ? 'text-content font-semibold'
                : isDone
                  ? 'text-content-secondary font-medium'
                  : 'text-content-muted/70 font-normal'
            }`}
          >
            {label}
          </span>
          {step.stage === 'tool' && context && !isPending && (
            <span className="inline-flex items-center gap-1 rounded-md bg-surface-sunken px-2 py-0.5 text-[10px] font-medium text-content-muted border border-line/70 shrink-0">
              <Icon className="w-2.5 h-2.5 shrink-0" aria-hidden="true" />
              <span className="truncate max-w-[140px]">{context}</span>
            </span>
          )}
        </div>
      </div>

      {durationLabel && (
        <span
          className={`text-[11px] font-mono tabular-nums shrink-0 mt-0.5 ${
            isRunning ? 'text-accent font-medium' : 'text-content-subtle'
          }`}
        >
          {durationLabel}
        </span>
      )}
    </div>
  );
};

/**
 * Ringkasan checkpoint yang dapat dibuka-tutup pada pesan asisten yang sudah selesai
 * maupun saat streaming teks jawaban berlangsung.
 */
export const ProcessCheckpointsSummary = ({ steps = [], defaultExpanded = false }) => {
  const { t } = useLanguage();
  const [expanded, setExpanded] = useState(defaultExpanded);

  const visibleSteps = Array.isArray(steps)
    ? steps.filter((s) => s && s.stage !== 'done' && s.status !== 'pending')
    : [];

  if (visibleSteps.length === 0) return null;

  const totalMs = visibleSteps.reduce((acc, s) => acc + (Number(s.durationMs) || 0), 0);
  const countText = visibleSteps.length === 1
    ? t('thinking.stepCompletedSingle')
    : t('thinking.stepsCompleted', { count: visibleSteps.length });

  return (
    <div className="mb-3 max-w-full">
      <button
        type="button"
        onClick={() => setExpanded((prev) => !prev)}
        aria-expanded={expanded}
        className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-xl text-xs font-medium bg-surface-sunken/80 hover:bg-surface-hover text-content-secondary border border-line/80 transition-colors cursor-pointer max-w-full"
      >
        <span className="flex h-3.5 w-3.5 shrink-0 items-center justify-center rounded-full bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
          <Check className="w-2.5 h-2.5 stroke-[2.5]" aria-hidden="true" />
        </span>
        <span className="truncate">{countText}</span>
        {totalMs > 0 && (
          <span className="text-[11px] font-mono text-content-subtle tabular-nums shrink-0">
            · {formatStepDuration(totalMs)}
          </span>
        )}
        {expanded ? (
          <ChevronDown className="w-3.5 h-3.5 text-content-subtle shrink-0" aria-hidden="true" />
        ) : (
          <ChevronRight className="w-3.5 h-3.5 text-content-subtle shrink-0" aria-hidden="true" />
        )}
      </button>

      {expanded && (
        <div className="mt-2 ml-1.5 pl-3 border-l-2 border-line/70 space-y-0.5 animate-fadeIn">
          {visibleSteps.map((step, idx) => (
            <CheckpointRow key={step.id || `chk-${idx}`} step={{ ...step, status: 'done' }} t={t} />
          ))}
        </div>
      )}
    </div>
  );
};

const ThinkingIndicator = ({ progress, steps = [], onStop, onComplete }) => {
  const { t } = useLanguage();
  const targetPercent = computeTargetPercent(progress);
  const [displayPercent, setDisplayPercent] = useState(() => targetPercent);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const mountTimeRef = useRef(Date.now());

  const checklistSteps = Array.isArray(steps) && steps.length > 0
    ? steps.filter((s) => s && s.stage !== 'done')
    : (progress && progress.stage !== 'done'
        ? [{
            id: 'fallback-active',
            stage: progress.stage,
            label: progress.label,
            server: progress.server,
            startedAt: mountTimeRef.current,
            status: 'running',
          }]
        : []);

  const runningStep = [...checklistSteps].reverse().find((s) => s.status === 'running') || null;
  const doneCount = checklistSteps.filter((s) => s.status === 'done').length;
  const totalCount = checklistSteps.length;

  const { Icon, context, isSpinning } = resolveContext(runningStep || progress, t);
  const activeLabel = resolveStepText(runningStep || progress, t, true);
  const firstStartedAt = checklistSteps.find((s) => s?.startedAt)?.startedAt || mountTimeRef.current;
  const totalElapsedMs = Math.max(0, nowMs - firstStartedAt);

  const targetRef = useRef(targetPercent);
  const isDoneRef = useRef(progress?.stage === 'done');
  const tickCountRef = useRef(0);

  useEffect(() => {
    targetRef.current = targetPercent;
    isDoneRef.current = progress?.stage === 'done';
  }, [targetPercent, progress?.stage]);

  useEffect(() => {
    const interval = setInterval(() => {
      tickCountRef.current += 1;
      setDisplayPercent((prev) => advanceProgress(
        prev, targetRef.current, isDoneRef.current, tickCountRef.current,
      ));
    }, progress?.stage === 'done' ? 16 : 50);
    return () => clearInterval(interval);
  }, [progress?.stage]);

  useEffect(() => {
    const timer = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);

  useEffect(() => {
    if (displayPercent !== 100 || progress?.stage !== 'done') return undefined;
    const timer = setTimeout(() => onComplete?.(), 150);
    return () => clearTimeout(timer);
  }, [displayPercent, progress?.stage, onComplete]);

  return (
    <div className="flex items-start gap-2.5 sm:gap-3 my-3 animate-fadeIn max-w-full" role="status" aria-live="polite">
      <div className="w-8 h-8 rounded-xl bg-accent/15 text-accent border border-accent/25 flex items-center justify-center mt-1 shrink-0 shadow-2xs">
        <Icon className={`w-4 h-4 ${isSpinning ? 'animate-spin' : 'animate-pulse'}`} aria-hidden="true" />
      </div>

      <div className="min-w-0 flex-1 max-w-lg space-y-2 overflow-hidden">
        {/* Kartu Checklist Utama (seluruh step tampil dari awal dan dicentang satu per satu) */}
        <div className="bg-surface border border-line/80 rounded-2xl rounded-tl-xs p-3.5 sm:p-4 shadow-xs space-y-2.5 overflow-hidden">
          {/* Header: Judul Checklist + Rasio Step + Persentase + Stop */}
          <div className="flex items-center justify-between gap-2 flex-wrap pb-1 border-b border-line/60">
            <div className="flex items-center gap-2 min-w-0">
              <span className="text-[11px] font-semibold uppercase tracking-wider text-content-subtle truncate">
                {t('thinking.processLog')}
              </span>
              {totalCount > 0 && (
                <span className="text-[11px] font-mono font-semibold text-content-muted bg-surface-sunken px-1.5 py-0.5 rounded-md border border-line/60 tabular-nums shrink-0">
                  {doneCount}/{totalCount}
                </span>
              )}
            </div>

            <div className="flex items-center gap-2 shrink-0 ml-auto">
              <span className="text-xs font-mono font-bold text-accent tabular-nums">
                {displayPercent}%
              </span>
              {onStop && (
                <button
                  type="button"
                  onClick={onStop}
                  className="flex items-center gap-1 text-[11px] font-semibold text-content-muted hover:text-rose-500 hover:bg-rose-500/10 border border-line/80 rounded-lg px-2 py-0.5 transition-all shrink-0 cursor-pointer active:scale-95"
                >
                  <Square className="w-2.5 h-2.5 fill-current" aria-hidden="true" />
                  {t('thinking.stop')}
                </button>
              )}
            </div>
          </div>

          {/* Daftar Checklist Lengkap: Selesai (✓), Berjalan (spinner), Menunggu (○) */}
          <div className="space-y-0.5">
            {checklistSteps.map((step, idx) => (
              <CheckpointRow
                key={step.id || `step-${idx}`}
                step={step}
                t={t}
                nowMs={nowMs}
              />
            ))}
          </div>

          {/* Progress Bar Tipis */}
          <div
            className="h-1 w-full bg-surface-sunken rounded-full overflow-hidden border border-line/40"
            role="progressbar"
            aria-valuenow={displayPercent}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-label={t('thinking.progressAria', { label: activeLabel })}
          >
            <div
              className="h-full bg-gradient-to-r from-indigo-500 to-violet-600 rounded-full transition-[width] duration-150"
              style={{ width: `${displayPercent}%` }}
            />
          </div>
        </div>

        {/* Baris Fokus Aktif di Bawah Kartu (gaya Antigravity) */}
        <div className="flex items-center justify-between gap-2 px-1 text-[11px] text-content-muted min-w-0">
          <div className="flex items-center gap-1.5 min-w-0 truncate">
            <span className="relative flex h-1.5 w-1.5 shrink-0">
              <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-accent/60 opacity-75" />
              <span className="relative inline-flex rounded-full h-1.5 w-1.5 bg-accent" />
            </span>
            <span className="truncate font-medium">{context}</span>
          </div>
          {totalElapsedMs >= 1000 && (
            <span className="font-mono text-content-subtle tabular-nums shrink-0">
              {formatLiveSeconds(totalElapsedMs)}
            </span>
          )}
        </div>
      </div>
    </div>
  );
};

export default ThinkingIndicator;
