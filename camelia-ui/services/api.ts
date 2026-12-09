const API_BASE_URL: string = 'http://localhost:5000/api';

export interface ResultItem {
    filename: string;
    original: string;
    processed: string;
}

export interface ArchiveResult {
    filename: string;
    downloadable: boolean;
    local_path: string | null;
    original_deleted: boolean;
}

export interface LocalCbzSource {
    name: string;
    path: string;
    relative_path: string;
    destination: string;
    reason?: string;
}

export type ProcessingType = 'black_bars' | 'transparent_black' | 'white_bars' | 'mosaic';
export type OutputLocation = 'automatic' | 'camelia' | 'custom';

export interface ProcessingStatus {
    status: 'processing' | 'completed' | 'error' | 'cancelled';
    results?: Array<{ filename: string }>;
    archive?: ArchiveResult;
}

export interface ApiResponse {
    success: boolean;
    session_id: string;
    results: Array<{
        filename: string;
    }>;
    error?: string;
}

/**
 * Process images using the Camelia API
 */
export async function processImages(
    files: File[],
    processingTypes: ProcessingType[],
    localCbzPath = '',
    sourceRelativePath = '',
    outputLocation: OutputLocation = 'automatic',
    outputRoot = '',
    reprocess = false
): Promise<{ sessionId: string }> {
    // Create form data with files
    const formData = new FormData();

    // Append each file to the form data
    files.forEach((file) => {
        formData.append('files', file);
    });

    formData.append('model_types', JSON.stringify(processingTypes));
    // Older API versions can still process the first selected pass.
    if (processingTypes[0]) formData.append('model_type', processingTypes[0]);
    if (localCbzPath.trim()) {
        formData.append('source_path', localCbzPath.trim());
    }
    if (sourceRelativePath.trim()) {
        formData.append('source_relative_path', sourceRelativePath.trim());
    }
    if (outputRoot.trim()) {
        formData.append('output_root', outputRoot.trim());
    }
    formData.append('output_location', outputLocation);
    formData.append('reprocess', String(reprocess));

    // Make API request to process images
    const response = await fetch(`${API_BASE_URL}/process`, {
        method: 'POST',
        body: formData
    });

    const data = (await readJsonResponse(response, 'Failed to process images')) as ApiResponse;

    if (!response.ok) {
        throw new Error(data.error || 'Failed to process images');
    }

    if (!data.success || !data.session_id) {
        throw new Error('Invalid response from server');
    }

    return { sessionId: data.session_id };
}

export interface LibraryScanStatus {
    id: number;
    root_path: string;
    status: 'running' | 'paused' | 'stopped' | 'completed' | 'failed';
    current_path: string | null;
    total_found: number;
    scanned_count: number;
    eligible_count: number;
    skipped_count: number;
    parse_error_count: number;
}

export interface LibraryBacklogStatus {
    single_book_id?: number | null;
    allowed_roots: string[];
    comic_automation_handoff_configured: boolean;
    source_registration_configured: boolean;
    backup_offload_configured: boolean;
    scan: LibraryScanStatus | null;
    queue_status: 'running' | 'paused' | 'stopped';
    known_types_only: boolean;
    batch_schedule: {
        enabled: boolean;
        auto_resume: boolean;
        root: string;
        timezone: string;
        windows: string;
        in_window: boolean;
        window_ends_at: string | null;
        next_window_at: string | null;
    };
    counts: Record<'discovered' | 'eligible' | 'queued' | 'held' | 'processing' | 'completed' | 'failed' | 'quarantined' | 'skipped', number>;
    /** When "Reset statistics" was last pressed; outcome counters count from then. */
    stats_reset_at?: string | null;
    /** Latest scan's counters, zero until a scan starts after the last reset. */
    scan_totals?: { found: number; scanned: number; eligible: number };
    current_file: string | null;
    current_stage: string | null;
    recent_books: LibraryBookProgress[];
    /** Outcomes since the queue last started; null before the first start. */
    run?: LibraryRunSummary | null;
    /** The failure that made the worker pause the queue; null for a manual pause. */
    pause_reason?: { event_type: string; message: string; at: string } | null;
    events: Array<{
        id: number;
        event_type: string;
        message: string;
        created_at: string;
    }>;
}

export interface LibraryRunSummary {
    started_at: string;
    outcomes: Record<'completed' | 'failed' | 'quarantined' | 'skipped', number>;
    done: number;
    /** done plus what is still queued. */
    total: number;
    pages_changed: number;
    /** Completed books this run that have a measured pages_changed. */
    books_measured: number;
}

export interface LibraryBookProgress {
    id: number;
    source_path: string;
    state: string;
    attempts: number;
    current_stage: string | null;
    last_error: string | null;
    started_at: string | null;
    completed_at: string | null;
    duration_seconds: number | null;
    updated_at: string;
    auto_detect: number;
    detected_methods: ProcessingType[] | null;
    detected_pages: Partial<Record<ProcessingType, string[]>> | null;
    detected_page_counts: Partial<Record<ProcessingType, number>> | null;
    detection_checked_at: string | null;
    detection_duration_seconds: number | null;
    detection_page_count: number | null;
    archive_page_count: number | null;
    series_path: string | null;
    /** Processed pages that visibly changed; null for books finished before it was measured. */
    pages_changed?: number | null;
    selected_sequence: ProcessingType[];
    stages: Array<{
        stage: ProcessingType;
        recorded_tag: boolean;
        state: 'not_selected' | 'pending' | 'running' | 'passed' | 'completed' | 'failed' | 'interrupted';
        applied_at: string | null;
        started_at: string | null;
        passed_at: string | null;
        duration_seconds: number | null;
        last_error: string | null;
    }>;
    finalization: Array<{
        phase: string;
        state: 'running' | 'completed' | 'failed' | 'interrupted';
        started_at: string | null;
        completed_at: string | null;
        duration_seconds: number | null;
        last_error: string | null;
    }>;
}

/**
 * Parse a JSON API reply, turning a non-JSON body (a proxy or server error
 * page) into a readable error instead of a raw JSON syntax error.
 */
async function readJsonResponse(response: Response, fallback: string): Promise<any> {
    const text = await response.text();
    try {
        return JSON.parse(text);
    } catch {
        const status = `${response.status} ${response.statusText}`.trim();
        throw new Error(`${fallback} (HTTP ${status}; the server did not return JSON)`);
    }
}

async function backlogRequest(path = '', options?: RequestInit): Promise<any> {
    const response = await fetch(`${API_BASE_URL}/library-backlog${path}`, options);
    const data = await readJsonResponse(response, 'Library backlog request failed');
    if (!response.ok) throw new Error(data.error || 'Library backlog request failed');
    return data;
}

export async function getLibraryBacklog(): Promise<LibraryBacklogStatus> {
    return backlogRequest() as Promise<LibraryBacklogStatus>;
}

export interface LibraryPrunePreview {
    missing_count: number;
    removed_count: number;
    by_state: Record<string, number>;
    kept_count: number;
    unverified_count: number;
    unavailable_roots: Array<{ root: string; error: string }>;
    snapshot_digest: string;
    samples: Array<{ source_path: string; state: string }>;
}

/** Preview all statuses, or apply exactly the snapshot the operator reviewed. */
export async function pruneMissingLibraryBooks(preview?: LibraryPrunePreview): Promise<LibraryPrunePreview> {
    return backlogRequest('/books/prune-missing', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(preview
            ? { dry_run: false, expected_count: preview.missing_count, snapshot_digest: preview.snapshot_digest }
            : { dry_run: true })
    }) as Promise<LibraryPrunePreview>;
}

export async function getLibraryBookProgress(sourcePath: string): Promise<LibraryBookProgress> {
    return backlogRequest(`/book-progress?source_path=${encodeURIComponent(sourcePath)}`) as Promise<LibraryBookProgress>;
}

export async function startLibraryScan(root: string): Promise<number> {
    const data = await backlogRequest('/scan/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ root })
    });
    return data.scan_id as number;
}

export async function controlLibraryScan(
    scanId: number,
    action: 'pause' | 'resume' | 'stop'
): Promise<void> {
    await backlogRequest(`/scan/${scanId}/${action}`, { method: 'POST' });
}

/** Restart the displayed outcome counters from zero; no book record changes. */
export async function resetLibraryStatistics(): Promise<void> {
    await backlogRequest('/stats/reset', { method: 'POST' });
}

export async function controlLibraryQueue(action: 'pause' | 'resume' | 'stop' | 'cancel-current'): Promise<void> {
    await backlogRequest(`/queue/${action}`, { method: 'POST' });
}

/** Run only this queued identity through the normal pipeline, then pause. */
export async function runOneLibraryBook(bookId: number): Promise<void> {
    await backlogRequest('/queue/one', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ book_id: bookId })
    });
}

export async function controlLibraryDetectionMode(enabled: boolean): Promise<void> {
    await backlogRequest('/known-types-only', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled })
    });
}

export async function controlLibrarySchedule(enabled: boolean): Promise<void> {
    await backlogRequest('/schedule', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled })
    });
}

export async function requeueLibraryBook(
    sourcePath: string,
    modelTypes: ProcessingType[],
    reprocess: boolean,
    automatic = false
): Promise<ProcessingType[]> {
    const data = await backlogRequest('/queue/book', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ source_path: sourcePath, model_types: modelTypes, reprocess, automatic })
    });
    return data.selected_sequence as ProcessingType[];
}

export type BulkRequeueScope = 'completed' | 'all';

export interface BulkRequeuePreview {
    root: string;
    scope: BulkRequeueScope;
    count: number;
    max_id: number;
}

export interface BulkRequeueBatch {
    visited: number;
    queued: number;
    refused: Record<string, number>;
    examples: Array<{ source_path: string; error: string }>;
    next_after_id: number;
    done: boolean;
}

export async function previewBulkRequeue(root: string, scope: BulkRequeueScope): Promise<BulkRequeuePreview> {
    return backlogRequest('/queue/bulk', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ root, scope, dry_run: true })
    }) as Promise<BulkRequeuePreview>;
}

export async function bulkRequeueBatch(
    preview: BulkRequeuePreview,
    modelTypes: ProcessingType[],
    reprocess: boolean,
    automatic: boolean,
    afterId: number,
    limit = 50
): Promise<BulkRequeueBatch> {
    return backlogRequest('/queue/bulk', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            root: preview.root, scope: preview.scope, dry_run: false, model_types: modelTypes,
            reprocess, automatic, after_id: afterId, max_id: preview.max_id, limit
        })
    }) as Promise<BulkRequeueBatch>;
}

export interface LibraryQueueBook {
    id: number;
    source_path: string;
    root_path: string;
    metadata_title: string | null;
    state: string;
    attempts: number;
    current_stage: string | null;
    last_error: string | null;
    selected_sequence: ProcessingType[];
    auto_detect: number;
    queue_priority: number;
    archive_page_count: number | null;
    series_path: string | null;
    deferred: boolean;
    updated_at: string;
}

export interface LibraryQueuePage {
    items: LibraryQueueBook[];
    total: number;
    counts: Record<string, number>;
    offset: number;
    limit: number;
}

export type LibraryQueueEdit = 'next' | 'normal' | 'hold' | 'release';

export async function getLibraryQueueBooks(
    state: string, query: string, root: string, offset = 0
): Promise<LibraryQueuePage> {
    const params = new URLSearchParams({ state, query, root, offset: String(offset), limit: '50' });
    return backlogRequest(`/books?${params}`);
}

export async function editLibraryQueueBooks(bookIds: number[], action: LibraryQueueEdit): Promise<void> {
    await backlogRequest('/books/edit', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ book_ids: bookIds, action })
    });
}

export async function listLocalCbzSources(
    sourcePaths: string[],
    outputLocation: OutputLocation,
    outputRoot = ''
): Promise<{ sources: LocalCbzSource[]; skipped: LocalCbzSource[] }> {
    const response = await fetch(`${API_BASE_URL}/local-cbz-sources`, {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json'
        },
        body: JSON.stringify({
            source_paths: sourcePaths.map((path) => path.trim()),
            output_location: outputLocation,
            output_root: outputRoot.trim()
        })
    });

    const data = await readJsonResponse(response, 'Failed to read the local CBZ directory');
    if (!response.ok) {
        throw new Error(data.error || 'Failed to read the local CBZ directory');
    }

    return {
        sources: data.sources as LocalCbzSource[],
        skipped: (data.skipped ?? []) as LocalCbzSource[]
    };
}

/**
 * Check the status of a processing job
 */
export async function checkProcessingStatus(sessionId: string): Promise<ProcessingStatus> {
    const response = await fetch(`${API_BASE_URL}/status/${sessionId}`);

    if (!response.ok) {
        throw new Error('Failed to check processing status');
    }

    const data = await response.json();

    return {
        status: data.status,
        results: data.results,
        archive: data.archive
    };
}

export function getArchiveDownloadUrl(sessionId: string, filename: string): string {
    return `${API_BASE_URL}/archives/${sessionId}/${encodeURIComponent(filename)}`;
}

/**
 * Stream logs from the processing job
 */
export function streamProcessingLogs(sessionId: string, onLog: (log: string) => void): () => void {
    const evtSource = new EventSource(`${API_BASE_URL}/logs/${sessionId}`);

    evtSource.onmessage = (event) => {
        if (event.data && event.data.trim()) {
            onLog(event.data);
            setTimeout(() => {
            }, 0);
        }
    };

    evtSource.onerror = () => {
        console.error('EventSource failed:', sessionId);
        evtSource.close();
    };

    return () => {
        evtSource.close();
    };
}

/**
 * Transform API results to the format for display
 */
export function transformResults(
    sessionId: string,
    results: Array<{ filename: string }>,
    originalFiles: File[] = []
): ResultItem[] {
    const imageFiles = originalFiles.filter((file) => /\.(png|jpe?g|webp|avif)$/i.test(file.name));
    const originalFilesByStem = new Map(
        imageFiles.map((file) => [file.name.replace(/\.[^.]+$/, '').toLowerCase(), file])
    );

    return results.map((result, index) => {
        const resultStem = result.filename.replace(/\.[^.]+$/, '').toLowerCase();
        const originalFile = originalFilesByStem.get(resultStem) ?? imageFiles[index];

        return {
            filename: result.filename,
            original: originalFile ? URL.createObjectURL(originalFile) : '',
            processed: `${API_BASE_URL}/results/${sessionId}/${result.filename}`
        };
    });
}

/**
 * Cancel a running processing job
 */
export async function cancelProcessingJob(sessionId: string): Promise<boolean> {
    try {
        const response = await fetch(`${API_BASE_URL}/cancel/${sessionId}`, {
            method: 'POST'
        });

        if (!response.ok) {
            const errorData = await readJsonResponse(response, 'Failed to cancel processing');
            throw new Error(errorData.error || 'Failed to cancel processing');
        }

        const data = await response.json();
        return data.success === true;
    } catch (error) {
        console.error('Error cancelling job:', error);
        return false;
    }
}
