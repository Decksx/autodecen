// Labels and formatting shared by the library-queue components.
import type { LibraryBookProgress, ProcessingType } from '@/services/api';

export const methodChoices: Array<{ value: ProcessingType; label: string }> = [
    { value: 'black_bars', label: 'Black bars' },
    { value: 'transparent_black', label: 'Transparent black' },
    { value: 'white_bars', label: 'White bars' },
    { value: 'mosaic', label: 'Mosaic' }
];

export function stageLabel(stage: string | null | undefined): string {
    if (!stage) return '';
    return methodChoices.find((item) => item.value === stage)?.label ?? stage.replaceAll('_', ' ');
}

/** Methods in pipeline order, whatever order they were ticked in. */
export function orderedMethods(selected: ProcessingType[]): ProcessingType[] {
    return methodChoices.map((item) => item.value).filter((value) => selected.includes(value));
}

export function bookTitle(path: string): string {
    return path.split(/[\\/]/).pop()?.replace(/\.cbz$/i, '') || path;
}

export function formatDuration(seconds: number): string {
    const total = Math.max(0, Math.round(seconds));
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const remaining = total % 60;
    const parts: string[] = [];
    if (hours) parts.push(`${hours}h`);
    if (minutes) parts.push(`${minutes}m`);
    if (remaining || !parts.length) parts.push(`${remaining}s`);
    return parts.join(' ');
}

export function formatLocalTimestamp(value: string): string {
    const date = new Date(value);
    const pad = (part: number) => String(part).padStart(2, '0');
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} `
        + `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

export function formatCount(value: number): string {
    return value.toLocaleString();
}

export function stageStatus(stage: LibraryBookProgress['stages'][number]): string {
    const duration = stage.duration_seconds !== null ? ` · ${formatDuration(stage.duration_seconds)}` : '';
    if (stage.state === 'completed') return `✓ Applied${duration}`;
    if (stage.state === 'not_selected' && stage.recorded_tag) return '✓ Recorded earlier';
    const prior = stage.applied_at ? '✓ Applied before · ' : (stage.recorded_tag ? '✓ Tagged before · ' : '');
    const labels: Record<LibraryBookProgress['stages'][number]['state'], string> = {
        not_selected: 'Not selected', pending: 'Pending', running: 'Running',
        passed: 'Pass finished; not installed', failed: 'Failed',
        interrupted: 'Interrupted', completed: 'Applied'
    };
    return prior + labels[stage.state] + (['passed', 'failed'].includes(stage.state) ? duration : '');
}

export function finalizationLabel(phase: string): string {
    const labels: Record<string, string> = {
        cbz_rebuild: 'CBZ rebuild',
        rebuilt_archive_verification: 'Rebuilt archive check',
        comicinfo_tagging: 'ComicInfo.xml tagging',
        original_backup: 'Original backup',
        destination_install: 'Install',
        installed_archive_verification: 'Installed archive check'
    };
    return labels[phase] ?? phase.replaceAll('_', ' ');
}

/** Pages the given pass works on: the detected pages in automatic mode, else the whole book. */
export function pagesForStage(book: LibraryBookProgress, stage: string | null): number | null {
    if (book.auto_detect && stage && book.detected_page_counts?.[stage as ProcessingType] !== undefined) {
        return book.detected_page_counts[stage as ProcessingType] ?? null;
    }
    return book.archive_page_count !== null && book.archive_page_count >= 0 ? book.archive_page_count : null;
}
