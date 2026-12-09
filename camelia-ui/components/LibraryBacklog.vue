<template>
    <section class="container mt-8 space-y-4">
        <!-- Status: what the queue is doing, how far this run has got, and why it stopped. -->
        <div class="bg-surface rounded-lg p-6 border border-overlay space-y-4" data-testid="queue-status">
            <div class="flex flex-wrap items-center justify-between gap-3">
                <div class="flex flex-wrap items-center gap-3">
                    <h2 class="text-xl text-foam">Library queue</h2>
                    <span class="rounded-full px-3 py-0.5 text-xs font-medium" :class="queuePill.css">{{ queuePill.label }}</span>
                    <select v-if="roots.length > 1" v-model="selectedRoot" aria-label="Library"
                        class="rounded-md bg-base border border-overlay px-2 py-1 text-sm text-text">
                        <option v-for="root in roots" :key="root" :value="root">{{ root }}</option>
                    </select>
                    <span v-else class="text-sm text-subtle">{{ selectedRoot }}</span>
                </div>
                <div class="flex flex-wrap gap-2">
                    <button class="control bg-iris text-base" :disabled="!canResume" @click="queueAction('resume')">Resume queue</button>
                    <button class="control bg-gold text-base" :disabled="busy || status?.queue_status !== 'running'" @click="queueAction('pause')">Pause after current book</button>
                    <button class="control bg-highlight-med text-text" :disabled="busy || status?.queue_status === 'stopped'" @click="queueAction('stop')">Stop after current book</button>
                    <button class="control bg-love text-base" :disabled="busy || (status?.counts.processing ?? 0) === 0"
                        title="Stops the current book's model run, keeps the archive unchanged and marks it skipped. Not possible once installation has started."
                        @click="queueAction('cancel-current')">Cancel current book</button>
                </div>
            </div>

            <p v-if="status?.pause_reason" role="alert" class="rounded-md border border-love bg-base p-3 text-sm text-love break-all">
                Paused automatically {{ formatLocalTimestamp(status.pause_reason.at) }}: {{ status.pause_reason.message }}
            </p>
            <p v-for="blocker in blockers" :key="blocker" class="text-sm text-love">{{ blocker }}</p>
            <p v-if="actionError" class="text-sm text-love" role="alert">{{ actionError }}</p>
            <p v-if="refreshError" class="text-sm text-love">{{ refreshError }}</p>

            <div v-if="run" class="space-y-2">
                <div class="flex flex-wrap items-baseline justify-between gap-2 text-sm">
                    <span class="text-text">This run: <strong class="text-foam">{{ formatCount(run.done) }} of {{ formatCount(run.total) }} books</strong> done</span>
                    <span class="text-xs text-subtle">started {{ formatLocalTimestamp(run.started_at) }}</span>
                </div>
                <div class="h-2 rounded-full bg-highlight-med overflow-hidden" role="progressbar"
                    :aria-valuenow="run.done" aria-valuemin="0" :aria-valuemax="run.total">
                    <div class="h-full bg-iris transition-all" :style="{ width: `${runPercent}%` }"></div>
                </div>
                <div class="flex flex-wrap gap-x-5 gap-y-1 text-xs text-subtle">
                    <span>Completed <strong class="text-foam">{{ formatCount(run.outcomes.completed) }}</strong></span>
                    <span>Skipped <strong class="text-text">{{ formatCount(run.outcomes.skipped) }}</strong></span>
                    <span>Failed <strong :class="run.outcomes.failed ? 'text-love' : 'text-text'">{{ formatCount(run.outcomes.failed) }}</strong></span>
                    <span>Moved to issues <strong :class="run.outcomes.quarantined ? 'text-love' : 'text-text'">{{ formatCount(run.outcomes.quarantined) }}</strong></span>
                    <span>Pages changed <strong class="text-foam">{{ formatCount(run.pages_changed) }}</strong>
                        <template v-if="run.books_measured < run.outcomes.completed"> (counted in {{ run.books_measured }} of {{ run.outcomes.completed }} books)</template>
                    </span>
                </div>
            </div>
            <p v-else class="text-xs text-subtle">Progress for a run appears here once the queue is started.</p>

            <div class="rounded-md bg-base border border-overlay p-4 space-y-2">
                <div class="text-xs uppercase tracking-wide text-subtle">Now processing</div>
                <template v-if="currentBook">
                    <div class="text-sm text-foam break-all">{{ bookTitle(currentBook.source_path) }}</div>
                    <div class="text-sm text-text">
                        <template v-if="currentStage">
                            {{ stageLabel(currentStage) }}
                            <template v-if="currentBook.selected_sequence.length > 1">
                                (pass {{ passNumber }} of {{ currentBook.selected_sequence.length }})
                            </template>
                            <template v-if="currentPages !== null">
                                on {{ currentPages }}<template v-if="currentBook.archive_page_count && currentPages !== currentBook.archive_page_count"> of {{ currentBook.archive_page_count }}</template> pages
                            </template>
                        </template>
                        <template v-else>Preparing</template>
                        <span v-if="currentBook.started_at" class="text-subtle"> · {{ formatDuration((now - Date.parse(currentBook.started_at)) / 1000) }} so far</span>
                    </div>
                    <BookProgressCard :book="currentBook" hide-title />
                </template>
                <p v-else-if="scan?.status === 'running'" class="text-sm text-text break-all">Crawling: {{ status?.current_file ?? scan.root_path }}</p>
                <p v-else class="text-sm text-subtle">Nothing is processing.</p>
            </div>

            <div class="flex flex-wrap gap-x-5 gap-y-1 text-xs text-subtle">
                <span class="text-text">Library totals<template v-if="status?.stats_reset_at"> since {{ formatLocalTimestamp(status.stats_reset_at) }}</template>:</span>
                <span v-for="item in totals" :key="item.label">{{ item.label }} <strong class="text-text">{{ formatCount(item.value) }}</strong></span>
            </div>
        </div>

        <!-- Books: the editable queue, recent results and the raw activity log, one at a time. -->
        <div class="bg-surface rounded-lg p-6 border border-overlay space-y-4">
            <div role="tablist" aria-label="Books" class="flex flex-wrap gap-1 border-b border-overlay">
                <button v-for="item in tabs" :key="item.value" role="tab" :aria-selected="tab === item.value"
                    class="px-4 py-2 text-sm -mb-px border-b-2"
                    :class="tab === item.value ? 'border-iris text-foam' : 'border-transparent text-subtle hover:text-text'"
                    @click="tab = item.value">
                    {{ item.label }}
                </button>
            </div>

            <div v-show="tab === 'queue'" role="tabpanel">
                <LibraryQueue :roots="roots" :can-run-one="canRunOne" @changed="refresh" @inspect="inspectBook" />
            </div>

            <div v-show="tab === 'recent'" ref="recentPanel" role="tabpanel" class="space-y-3">
                <p class="text-xs text-subtle">
                    The latest finished and running books. A pass only counts as applied once the rebuilt book is
                    installed and its tags are checked.
                </p>
                <div v-if="lookedUpBook" class="space-y-1">
                    <div class="flex items-center justify-between text-xs text-subtle">
                        <span>Looked up</span>
                        <button class="text-iris hover:text-foam" @click="lookedUpBook = null">Clear</button>
                    </div>
                    <BookProgressCard :book="lookedUpBook" />
                </div>
                <BookProgressCard v-for="book in recentBooks" :key="book.id" :book="book" />
                <p v-if="!recentBooks.length && !lookedUpBook" class="text-xs text-subtle">No processed books yet.</p>
            </div>

            <div v-show="tab === 'log'" role="tabpanel">
                <div class="max-h-96 overflow-auto rounded-md bg-base border border-overlay p-3 font-mono text-xs text-subtle">
                    <div v-for="event in newestEvents" :key="event.id" class="py-0.5 break-all"
                        :class="/fail|error/.test(event.event_type) ? 'text-love' : ''">
                        [{{ formatLocalTimestamp(event.created_at) }}] [{{ event.event_type }}] {{ event.message }}
                    </div>
                    <p v-if="!newestEvents.length">No events yet.</p>
                </div>
            </div>
        </div>

        <RequeuePanel v-model:book-path="requeuePath" :root="selectedRoot" @changed="refresh" @inspect="inspectBook" />

        <!-- Settings and rarely used controls, folded away. -->
        <details class="bg-surface rounded-lg border border-overlay">
            <summary class="cursor-pointer select-none p-4 text-foam">Settings, library crawl and help</summary>
            <div class="px-6 pb-6 space-y-5 text-sm text-text">
                <div class="space-y-2">
                    <h3 class="text-foam">Processing</h3>
                    <label class="flex items-center gap-2">
                        <input type="checkbox" :checked="status?.known_types_only ?? false"
                            :disabled="busy || status?.queue_status === 'running' || (status?.counts.processing ?? 0) > 0"
                            @change="detectionModeChanged" />
                        Only process books where a censorship type is detected
                    </label>
                    <p class="text-xs text-subtle">
                        Each page gets at most one treatment. Bars win over mosaic, and finding any bar type skips
                        mosaic for that book. Books with no reliable detection stay unchanged. Methods you choose
                        when requeueing override this. Pause the queue to change it.
                    </p>
                    <label class="flex items-center gap-2">
                        <input type="checkbox" :checked="status?.batch_schedule?.enabled ?? false"
                            :disabled="busy || blockers.length > 0" @change="scheduleChanged" />
                        Only run X:\comix in the scheduled windows
                    </label>
                    <p class="text-xs text-subtle">
                        Every night 12am–5am and weekdays 9am–5pm, Mountain time. A running book finishes before the
                        queue waits. Camelia must stay running; this tab can be closed.
                    </p>
                    <p v-if="status?.batch_schedule?.enabled" class="text-xs text-foam">
                        {{ status.queue_status !== 'running' ? 'Queue paused, press Resume queue.' :
                            (status.batch_schedule.in_window ? 'Window open.' : 'Waiting for the next window.') }}
                        <template v-if="status.batch_schedule.next_window_at"> Next: {{ formatWindowTime(status.batch_schedule.next_window_at) }}.</template>
                        <template v-if="status.batch_schedule.window_ends_at"> Ends: {{ formatWindowTime(status.batch_schedule.window_ends_at) }}.</template>
                    </p>
                </div>

                <div class="space-y-2">
                    <h3 class="text-foam">Library crawl</h3>
                    <p class="text-xs text-subtle">
                        A crawl finds new and changed books and queues only methods not yet recorded in each
                        ComicInfo.xml. Books with old, unspecific tags stay skipped unless you requeue them.
                    </p>
                    <div class="flex flex-wrap items-center gap-2">
                        <button class="control bg-iris text-base" :disabled="busy || scan?.status === 'running'" @click="startScan">Start / resume crawl</button>
                        <button class="control bg-gold text-base" :disabled="busy || !scan || scan.status !== 'running'" @click="scanAction('pause')">Pause crawl</button>
                        <button class="control bg-highlight-med text-text" :disabled="busy || !scan || !['running', 'paused'].includes(scan.status)" @click="scanAction('stop')">Stop crawl</button>
                        <span class="text-xs text-subtle">Crawl: {{ scan?.status ?? 'not started' }}</span>
                    </div>
                    <div class="flex flex-wrap gap-x-5 text-xs text-subtle">
                        <span>Found <strong class="text-text">{{ formatCount(scanTotals.found) }}</strong></span>
                        <span>Scanned <strong class="text-text">{{ formatCount(scanTotals.scanned) }}</strong></span>
                        <span>Eligible <strong class="text-text">{{ formatCount(scanTotals.eligible) }}</strong></span>
                    </div>
                    <div class="flex flex-wrap items-center gap-3 text-xs text-subtle">
                        <button class="control bg-highlight-med text-text" :disabled="busy" @click="resetStatistics">Reset statistics</button>
                        <span>Zeroes the Completed, Skipped, Failed and Issues totals and the crawl counts. Queued always shows the real queue.</span>
                    </div>
                </div>

                <div class="space-y-1">
                    <h3 class="text-foam">Connections</h3>
                    <p v-for="line in integrationLines" :key="line.text" class="text-xs" :class="line.ok ? 'text-subtle' : 'text-love'">
                        {{ line.ok ? '✓' : '✗' }} {{ line.text }}
                    </p>
                </div>

                <div class="space-y-1">
                    <h3 class="text-foam">How the queue works</h3>
                    <ul class="list-disc pl-5 text-xs text-subtle space-y-1">
                        <li>Books over 350 pages, and series folders with more than 6 books, wait until the ordinary books are done. Order is otherwise first in, first out.</li>
                        <li>A book that fails detection or processing moves to a sibling <strong>_processing issues</strong> folder, keeping its subfolders. The error stays in the queue list and the queue carries on.</li>
                        <li>Originals are kept on C: until the new book is installed, then moved into series folders on F:. If that move fails, the queue pauses and the reason shows at the top.</li>
                        <li>Process next, Hold and Run this book only are in the Queue tab. Holding keeps the archive on disk.</li>
                    </ul>
                </div>
            </div>
        </details>
    </section>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue';
import {
    controlLibraryDetectionMode,
    controlLibraryQueue,
    controlLibrarySchedule,
    controlLibraryScan,
    getLibraryBacklog,
    getLibraryBookProgress,
    resetLibraryStatistics,
    startLibraryScan
} from '@/services/api';
import type { LibraryBacklogStatus, LibraryBookProgress, ProcessingType } from '@/services/api';
import {
    bookTitle, formatCount, formatDuration, formatLocalTimestamp, pagesForStage, stageLabel
} from '@/services/backlogFormat';
import BookProgressCard from '@/components/BookProgressCard.vue';
import LibraryQueue from '@/components/LibraryQueue.vue';
import RequeuePanel from '@/components/RequeuePanel.vue';

// Used only until the server reports allowed_roots. X: only: Tower's
// Z:\comics\Comix is the receive-only replica, and the API refuses it.
const fallbackRoots = ['X:\\comix'];
const status = ref<LibraryBacklogStatus | null>(null);
const selectedRoot = ref(fallbackRoots[0]);
const busy = ref(false);
const actionError = ref('');
const refreshError = ref('');
const lookedUpBook = ref<LibraryBookProgress | null>(null);
const requeuePath = ref('');
const recentPanel = ref<HTMLElement | null>(null);
// Refreshed with each poll so "so far" ticks without its own timer.
const now = ref(Date.now());
const tabs = [
    { value: 'queue', label: 'Queue' },
    { value: 'recent', label: 'Recent books' },
    { value: 'log', label: 'Activity log' }
] as const;
const tab = ref<typeof tabs[number]['value']>('queue');
let pollTimer: number | null = null;
let selectionInitialized = false;

const roots = computed(() => status.value?.allowed_roots?.length ? status.value.allowed_roots : fallbackRoots);
const scan = computed(() => status.value?.scan ?? null);
const run = computed(() => status.value?.run ?? null);
const runPercent = computed(() => run.value && run.value.total > 0
    ? Math.min(100, (run.value.done / run.value.total) * 100) : 0);

const currentBook = computed(() => status.value?.recent_books.find((book) => book.state === 'processing') ?? null);
const currentStage = computed(() => currentBook.value?.current_stage ?? status.value?.current_stage ?? null);
const passNumber = computed(() => currentBook.value && currentStage.value
    ? currentBook.value.selected_sequence.indexOf(currentStage.value as ProcessingType) + 1 : 0);
const currentPages = computed(() => currentBook.value ? pagesForStage(currentBook.value, currentStage.value) : null);
const recentBooks = computed(() => (status.value?.recent_books ?? []).filter(
    (book) => book.state !== 'processing' && book.id !== lookedUpBook.value?.id
));
const newestEvents = computed(() => [...(status.value?.events ?? [])].reverse());

// Missing integrations block processing; say so at the top, not in a fold.
const blockers = computed(() => {
    const current = status.value;
    if (!current) return [];
    const lines: string[] = [];
    if (!current.backup_offload_configured) lines.push('F: original-backup offload is not configured, so processing is blocked.');
    if (selectedRoot.value.toLowerCase() === 'x:\\comix') {
        if (!current.comic_automation_handoff_configured) lines.push('ComicAutomation handoff is not configured, so X: processing is blocked.');
        if (!current.source_registration_configured) lines.push('X: source registration is not configured, so X: processing is blocked.');
    }
    return lines;
});
const integrationLines = computed(() => [
    { ok: !!status.value?.backup_offload_configured, text: 'Originals are backed up to F: after each book' },
    { ok: !!status.value?.comic_automation_handoff_configured, text: 'Finished books are handed to ComicAutomation' },
    { ok: !!status.value?.source_registration_configured, text: 'Untracked X: books are registered and hashed before processing' }
]);

const canResume = computed(() => !busy.value && !!status.value && status.value.single_book_id == null
    && blockers.value.length === 0 && status.value.queue_status !== 'running');
// A named run has the same integration gates as normal processing, and
// cannot compete with an active worker or an automatic batch schedule.
const canRunOne = computed(() => {
    const current = status.value;
    return !!current && !busy.value && current.queue_status !== 'running' && current.single_book_id == null
        && current.counts.processing === 0 && !current.batch_schedule.enabled
        && current.backup_offload_configured && current.comic_automation_handoff_configured
        && current.source_registration_configured;
});

const queuePill = computed(() => {
    const current = status.value;
    if (!current) return { label: 'Loading', css: 'bg-highlight-med text-subtle' };
    if (current.single_book_id != null) return { label: 'Running one book', css: 'bg-iris text-base' };
    if (current.queue_status === 'running') {
        if (current.batch_schedule.enabled && !current.batch_schedule.in_window) {
            return { label: 'Waiting for window', css: 'bg-gold text-base' };
        }
        return { label: 'Running', css: 'bg-foam text-base' };
    }
    if (current.counts.processing > 0) return { label: 'Finishing current book', css: 'bg-gold text-base' };
    if (current.pause_reason) return { label: 'Paused by an error', css: 'bg-love text-base' };
    return current.queue_status === 'stopped'
        ? { label: 'Stopped', css: 'bg-highlight-med text-text' }
        : { label: 'Paused', css: 'bg-highlight-med text-text' };
});

const totals = computed(() => [
    { label: 'Queued', value: status.value?.counts.queued ?? 0 },
    { label: 'Held', value: status.value?.counts.held ?? 0 },
    { label: 'Completed', value: status.value?.counts.completed ?? 0 },
    { label: 'Skipped', value: status.value?.counts.skipped ?? 0 },
    { label: 'Failed', value: status.value?.counts.failed ?? 0 },
    { label: 'Issues', value: status.value?.counts.quarantined ?? 0 }
]);
const scanTotals = computed(() => ({
    // The server zeroes these until a scan starts after the last reset.
    found: status.value?.scan_totals?.found ?? scan.value?.total_found ?? 0,
    scanned: status.value?.scan_totals?.scanned ?? scan.value?.scanned_count ?? 0,
    eligible: status.value?.scan_totals?.eligible ?? scan.value?.eligible_count ?? 0
}));

async function refresh(): Promise<void> {
    try {
        status.value = await getLibraryBacklog();
        now.value = Date.now();
        if (!selectionInitialized && status.value.scan?.root_path) {
            selectedRoot.value = status.value.scan.root_path;
        }
        selectionInitialized = true;
        refreshError.value = '';
    } catch (cause) {
        refreshError.value = cause instanceof Error ? cause.message : 'Could not load backlog status';
    }
}

async function act(action: () => Promise<unknown>): Promise<void> {
    busy.value = true;
    actionError.value = '';
    try {
        await action();
        await refresh();
    } catch (cause) {
        actionError.value = cause instanceof Error ? cause.message : 'Backlog action failed';
    } finally {
        busy.value = false;
    }
}

function startScan(): void {
    void act(() => startLibraryScan(selectedRoot.value));
}

function scanAction(action: 'pause' | 'stop'): void {
    if (!scan.value) return;
    void act(() => controlLibraryScan(scan.value!.id, action));
}

function resetStatistics(): void {
    if (!window.confirm('Reset the statistics to zero? This only changes the counters; no book or queue entry is touched.')) {
        return;
    }
    void act(() => resetLibraryStatistics());
}

function queueAction(action: 'pause' | 'resume' | 'stop' | 'cancel-current'): void {
    void act(() => controlLibraryQueue(action));
}

function detectionModeChanged(event: Event): void {
    const checkbox = event.target as HTMLInputElement;
    void act(() => controlLibraryDetectionMode(checkbox.checked)).finally(() => {
        checkbox.checked = status.value?.known_types_only ?? false;
    });
}

function scheduleChanged(event: Event): void {
    void act(() => controlLibrarySchedule((event.target as HTMLInputElement).checked));
}

function formatWindowTime(value: string): string {
    return new Intl.DateTimeFormat(undefined, {
        weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit',
        timeZone: 'America/Denver', timeZoneName: 'short'
    }).format(new Date(value));
}

// "View progress" in the queue and "Show its progress" in Requeue both land
// here: the book opens at the top of the Recent books tab, and its path is
// filled into Requeue so it can be sent straight back.
function inspectBook(path: string): void {
    requeuePath.value = path;
    void act(async () => {
        lookedUpBook.value = await getLibraryBookProgress(path);
        tab.value = 'recent';
        await nextTick();
        recentPanel.value?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
}

onMounted(async () => {
    await refresh();
    pollTimer = window.setInterval(refresh, 2000);
});

onUnmounted(() => {
    if (pollTimer !== null) window.clearInterval(pollTimer);
});
</script>

<style scoped>
.control {
    border-radius: 0.375rem;
    padding: 0.4rem 0.8rem;
    font-size: 0.8125rem;
    font-weight: 500;
}
.control:disabled {
    cursor: not-allowed;
    opacity: 0.4;
}
</style>
