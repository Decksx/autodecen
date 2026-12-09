<template>
    <div class="bg-surface rounded-lg p-6 border border-overlay space-y-4" data-testid="requeue-panel">
        <div>
            <h2 class="text-lg text-foam">Requeue books</h2>
            <p class="text-xs text-subtle">Send books in {{ root }} back through Camelia with the methods you choose.</p>
        </div>

        <fieldset class="flex flex-wrap gap-x-5 gap-y-2 text-sm text-text" :disabled="bulkRunning">
            <legend class="sr-only">Which books</legend>
            <label class="flex items-center gap-2"><input v-model="target" type="radio" value="one" />One book</label>
            <label class="flex items-center gap-2"><input v-model="target" type="radio" value="completed" />All completed books</label>
            <label class="flex items-center gap-2"><input v-model="target" type="radio" value="all" />Entire library</label>
        </fieldset>

        <div v-if="target === 'one'" class="flex flex-col sm:flex-row gap-2">
            <input v-model="bookPath" type="text" placeholder="Full path to a CBZ in the crawled library"
                class="flex-1 rounded-md bg-base border border-overlay px-3 py-2 text-sm text-text" />
            <button class="rounded-md px-3 py-2 text-sm bg-highlight-med text-text disabled:opacity-40"
                :disabled="busy || !bookPath.trim()" @click="emit('inspect', bookPath.trim())">
                Show its progress
            </button>
        </div>
        <p v-else class="text-xs text-subtle">
            {{ target === 'completed' ? 'Every completed book' : 'Every book except held and processing ones' }}.
            Count first, then queue. Large runs go in batches and can be stopped between them.
        </p>

        <div class="rounded-md bg-base border border-overlay p-4 space-y-3 text-sm text-text">
            <label class="flex items-center gap-2">
                <input v-model="automatic" type="checkbox" :disabled="bulkRunning" />
                Automatic: re-check each book and queue only methods it hasn't had
            </label>
            <template v-if="!automatic">
                <div class="flex flex-wrap items-center gap-x-4 gap-y-2">
                    <label v-for="method in methodChoices" :key="method.value" class="flex items-center gap-1">
                        <input v-model="methods" type="checkbox" :value="method.value" :disabled="bulkRunning" />
                        {{ method.label }}
                    </label>
                    <button type="button" class="text-xs text-iris hover:text-foam" :disabled="bulkRunning"
                        @click="methods = methodChoices.map((item) => item.value)">Select all</button>
                </div>
                <label class="flex items-center gap-2">
                    <input v-model="reprocess" type="checkbox" :disabled="bulkRunning" />
                    Reprocess: run them even where the book already records them
                </label>
                <p class="text-xs text-subtle">
                    Chosen methods run on every page. Without Reprocess, a book that already records every
                    chosen method is left alone.
                </p>
            </template>
        </div>

        <div class="flex flex-wrap items-center gap-2">
            <template v-if="target === 'one'">
                <button class="rounded-md px-4 py-2 text-sm font-medium bg-iris text-base disabled:opacity-40"
                    :disabled="busy || !bookPath.trim() || !methodsReady" @click="queueOne">
                    Queue this book
                </button>
            </template>
            <template v-else>
                <button class="rounded-md px-4 py-2 text-sm font-medium bg-highlight-med text-text disabled:opacity-40"
                    :disabled="bulkRunning || busy" @click="previewBulk">
                    {{ busy && !bulkRunning ? 'Counting…' : 'Count books' }}
                </button>
                <button class="rounded-md px-4 py-2 text-sm font-medium bg-iris text-base disabled:opacity-40"
                    :disabled="bulkRunning || busy || !preview || preview.count === 0 || !methodsReady"
                    @click="startBulk">
                    Queue {{ preview ? formatCount(preview.count) : '' }} books
                </button>
                <button v-if="bulkRunning" class="rounded-md px-4 py-2 text-sm font-medium bg-love text-base"
                    @click="stopRequested = true">Stop</button>
            </template>
        </div>

        <p v-if="preview && target !== 'one'" class="text-xs text-subtle" role="status">
            {{ formatCount(preview.count) }} {{ preview.scope === 'completed' ? 'completed ' : '' }}books in {{ preview.root }}.
            <template v-if="progress">
                Checked {{ formatCount(progress.visited) }} · queued {{ formatCount(progress.queued) }}
                <template v-for="(count, reason) in progress.refused" :key="reason"> · {{ reason }}: {{ count }}</template>
                <template v-if="progress.finished"> · {{ progress.stopped ? 'stopped' : 'done' }}</template>
            </template>
        </p>
        <p v-if="notice" class="text-xs text-foam" role="status">{{ notice }}</p>
        <p v-if="error" class="text-xs text-love" role="alert">{{ error }}</p>
    </div>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { bulkRequeueBatch, previewBulkRequeue, requeueLibraryBook } from '@/services/api';
import type { BulkRequeuePreview, ProcessingType } from '@/services/api';
import { formatCount, methodChoices, orderedMethods, stageLabel } from '@/services/backlogFormat';

const props = defineProps<{ root: string }>();
const emit = defineEmits<{ changed: []; inspect: [path: string] }>();
/** The queue table's "Requeue" fills in a path through this model. */
const bookPath = defineModel<string>('bookPath', { default: '' });

const target = ref<'one' | 'completed' | 'all'>('completed');
const automatic = ref(false);
const methods = ref<ProcessingType[]>(['white_bars', 'mosaic']);
const reprocess = ref(false);
const busy = ref(false);
const error = ref('');
const notice = ref('');
const preview = ref<BulkRequeuePreview | null>(null);
const bulkRunning = ref(false);
const stopRequested = ref(false);
const progress = ref<{
    visited: number; queued: number; refused: Record<string, number>; finished: boolean; stopped: boolean;
} | null>(null);

const methodsReady = computed(() => automatic.value || methods.value.length > 0);

function describe(): string {
    return automatic.value ? 'automatic processing'
        : orderedMethods(methods.value).map(stageLabel).join(', ') + (reprocess.value ? ' (reprocess)' : '');
}

async function queueOne(): Promise<void> {
    busy.value = true; error.value = ''; notice.value = '';
    const path = bookPath.value.trim();
    try {
        await requeueLibraryBook(
            path, orderedMethods(methods.value), automatic.value ? false : reprocess.value, automatic.value
        );
        notice.value = `Queued for ${describe()}.`;
        emit('changed');
        emit('inspect', path);
    } catch (cause) {
        error.value = cause instanceof Error ? cause.message : 'Could not queue the book';
    } finally {
        busy.value = false;
    }
}

async function previewBulk(): Promise<void> {
    const scope = target.value;
    if (scope === 'one') return;
    error.value = ''; notice.value = ''; progress.value = null; preview.value = null;
    busy.value = true;
    try {
        preview.value = await previewBulkRequeue(props.root, scope);
    } catch (cause) {
        error.value = cause instanceof Error ? cause.message : 'Could not count books';
    } finally {
        busy.value = false;
    }
}

// The preview fixes the population (max_id); batches page through it so a
// long run shows progress and can stop between batches. Books already
// queued by earlier batches stay queued when stopped.
async function startBulk(): Promise<void> {
    const fixed = preview.value;
    if (!fixed) return;
    if (!window.confirm(`Queue up to ${formatCount(fixed.count)} books in ${fixed.root} for ${describe()}?`)) return;
    bulkRunning.value = true; stopRequested.value = false; error.value = ''; notice.value = '';
    const totals = { visited: 0, queued: 0, refused: {} as Record<string, number>, finished: false, stopped: false };
    progress.value = { ...totals };
    let afterId = 0;
    try {
        while (true) {
            const batch = await bulkRequeueBatch(
                fixed, orderedMethods(methods.value), automatic.value ? false : reprocess.value, automatic.value, afterId
            );
            totals.visited += batch.visited;
            totals.queued += batch.queued;
            for (const [reason, count] of Object.entries(batch.refused)) {
                totals.refused[reason] = (totals.refused[reason] ?? 0) + count;
            }
            progress.value = { ...totals, refused: { ...totals.refused } };
            afterId = batch.next_after_id;
            if (batch.done) break;
            if (stopRequested.value) { totals.stopped = true; break; }
        }
    } catch (cause) {
        error.value = cause instanceof Error ? cause.message : 'Bulk requeue failed';
    } finally {
        totals.finished = true;
        progress.value = { ...totals, refused: { ...totals.refused } };
        bulkRunning.value = false;
        emit('changed');
    }
}

watch(() => [props.root, target.value], () => { preview.value = null; progress.value = null; });
watch(bookPath, (path) => { if (path) target.value = 'one'; });
</script>
