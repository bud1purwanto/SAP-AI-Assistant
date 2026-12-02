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
 * Indikator progres jawaban AI berbasis checkpoint per langkah (gaya Antigravity / Claude),
 * menampilkan riwayat langkah yang dapat dibuka-tutup beserta durasi real-time.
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

const cleanDoneLabel = (text) => {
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

const resolveStepText = (step, t, isDone = false) => {
  const raw = (step?.label || '').trim();
  const text = raw || resolveFallbackLabel(step, t);
  return isDone ? cleanDoneLabel(text) : text;
};

const CheckpointRow = ({ step, t }) => {
  const { Icon, context } = resolveContext(step, t);
  const label = resolveStepText(step, t, true);
  const durationLabel = step.durationMs != null ? formatStepDuration(step.durationMs) : null;

  return (
    <div className="flex items-start justify-between gap-2 py-1 text-xs min-w-0">
      <div className="flex items-start gap-2 min-w-0 flex-1">
        <span className="mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded-full bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
          <Check className="w-2.5 h-2.5 stroke-[2.5]" aria-hidden="true" />
        </span>
        <div className="min-w-0 flex-1">
          <span className="text-content-secondary font-medium break-words [overflow-wrap:anywhere] leading-snug">
            {label}
          </span>
          {step.stage === 'tool' && context && (
            <span className="ml-1.5 inline-flex items-center gap-1 rounded-md bg-surface-sunken px-1.5 py-0.5 text-[10px] font-medium text-content-muted border border-line/60 align-middle">
              <Icon className="w-2.5 h-2.5 shrink-0" aria-hidden="true" />
              <span className="truncate max-w-[120px]">{context}</span>
            </span>
          )}
        </div>
      </div>
      {durationLabel && (
        <span className="text-[11px] font-mono text-content-subtle tabular-nums shrink-0 mt-0.5">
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
    ? steps.filter((s) => s && s.stage !== 'done')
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
            <CheckpointRow key={step.id || `chk-${idx}`} step={step} t={t} />
          ))}
        </div>
      )}
    </div>
  );
};

const ThinkingIndicator = ({ progress, steps = [], onStop, onComplete }) => {
  const { t } = useLanguage();
  const targetPercent = computeTargetPercent(progress);
  const [displayPercent, setDisplayPercent] = useState(1);
  const [expanded, setExpanded] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const mountTimeRef = useRef(Date.now());

  const completedSteps = Array.isArray(steps)
    ? steps.filter((s) => s && s.status === 'done' && s.stage !== 'done')
    : [];
  const runningStep = Array.isArray(steps)
    ? [...steps].reverse().find((s) => s && s.status === 'running' && s.stage !== 'done')
    : null;

  const activeStep = runningStep || (progress && progress.stage !== 'done'
    ? {
        stage: progress.stage,
        label: progress.label,
        server: progress.server,
        startedAt: mountTimeRef.current,
        status: 'running',
      }
    : null);

  const { Icon, context, isSpinning } = resolveContext(activeStep || progress, t);
  const activeLabel = resolveStepText(activeStep || progress, t, false);
  const activeElapsedMs = activeStep?.startedAt ? Math.max(0, nowMs - activeStep.startedAt) : 0;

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

  // Timer 1 detik untuk durasi langkah aktif (gaya Antigravity / Claude)
  useEffect(() => {
    const timer = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);

  useEffect(() => {
    if (displayPercent !== 100 || progress?.stage !== 'done') return undefined;
    const timer = setTimeout(() => onComplete?.(), 150);
    return () => clearTimeout(timer);
  }, [displayPercent, progress?.stage, onComplete]);

  const completedCountLabel = completedSteps.length === 1
    ? t('thinking.stepCompletedSingle')
    : t('thinking.stepsCompleted', { count: completedSteps.length });

  return (
    <div className="flex items-start gap-2.5 sm:gap-3 my-3 animate-fadeIn max-w-full" role="status" aria-live="polite">
      <div className="w-8 h-8 rounded-xl bg-accent/15 text-accent border border-accent/25 flex items-center justify-center mt-1 shrink-0 shadow-2xs">
        <Icon className={`w-4 h-4 ${isSpinning ? 'animate-spin' : 'animate-pulse'}`} aria-hidden="true" />
      </div>

      <div className="bg-surface border border-line/80 rounded-2xl rounded-tl-xs p-3.5 sm:p-4 min-w-0 flex-1 max-w-lg shadow-xs space-y-2.5 overflow-hidden">
        {/* Baris Atas: Pill Checkpoint Selesai (bisa dibuka-tutup) + Persentase + Stop */}
        <div className="flex items-center justify-between gap-2 flex-wrap">
          {completedSteps.length > 0 ? (
            <button
              type="button"
              onClick={() => setExpanded((prev) => !prev)}
              aria-expanded={expanded}
              title={expanded ? t('thinking.hideCheckpoints') : t('thinking.showCheckpoints')}
              className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-xl text-xs font-semibold bg-surface-sunken hover:bg-surface-hover text-content-secondary border border-line/80 transition-colors cursor-pointer min-w-0 max-w-full"
            >
              <span className="flex h-3.5 w-3.5 shrink-0 items-center justify-center rounded-full bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
                <Check className="w-2.5 h-2.5 stroke-[2.5]" aria-hidden="true" />
              </span>
              <span className="truncate">{completedCountLabel}</span>
              {expanded ? (
                <ChevronDown className="w-3.5 h-3.5 text-content-subtle shrink-0" aria-hidden="true" />
              ) : (
                <ChevronRight className="w-3.5 h-3.5 text-content-subtle shrink-0" aria-hidden="true" />
              )}
            </button>
          ) : (
            <span className="text-[11px] font-semibold uppercase tracking-wider text-content-subtle">
              {t('thinking.processLog')}
            </span>
          )}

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

        {/* Daftar Checkpoint yang Sudah Selesai (expandable) */}
        {expanded && completedSteps.length > 0 && (
          <div className="ml-1.5 pl-3 border-l-2 border-line/70 space-y-0.5 py-0.5 animate-fadeIn">
            {completedSteps.map((step, idx) => (
              <CheckpointRow key={step.id || `done-${idx}`} step={step} t={t} />
            ))}
          </div>
        )}

        {/* Langkah Aktif Saat Ini (dengan dot berdenyut + durasi detik real-time) */}
        <div className="flex items-start justify-between gap-2.5 pt-0.5 min-w-0">
          <div className="flex items-start gap-2 min-w-0 flex-1">
            <span className="relative flex h-2 w-2 shrink-0 mt-1.5">
              <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-accent/60 opacity-75" />
              <span className="relative inline-flex rounded-full h-2 w-2 bg-accent" />
            </span>
            <div className="min-w-0 flex-1">
              <p className="text-xs sm:text-sm text-content font-semibold font-display break-words [overflow-wrap:anywhere] leading-snug">
                {activeLabel}
              </p>
              <span className="text-[11px] text-content-muted font-medium block mt-0.5 truncate">
                {context}
              </span>
            </div>
          </div>
          {activeElapsedMs >= 1000 && (
            <span className="text-[11px] font-mono text-content-subtle tabular-nums shrink-0 mt-0.5">
              {formatLiveSeconds(activeElapsedMs)}
            </span>
          )}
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
    </div>
  );
};

export default ThinkingIndicator;
