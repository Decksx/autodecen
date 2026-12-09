<template>
    <div class="rounded-md border border-overlay bg-base p-3 space-y-2 text-xs">
        <div class="flex flex-wrap items-baseline justify-between gap-2">
            <div class="min-w-0">
                <div v-if="!hideTitle" class="text-sm text-foam break-all">{{ bookTitle(book.source_path) }}</div>
                <div class="text-subtle break-all">{{ book.source_path }}</div>
            </div>
            <div class="text-right" :class="book.state === 'failed' || book.state === 'quarantined' ? 'text-love' : 'text-text'">
                {{ stateLabel }}
                <template v-if="book.duration_seconds !== null"> · {{ formatDuration(book.duration_seconds) }}</template>
                <template v-if="book.attempts > 1"> · attempt {{ book.attempts }}</template>
            </div>
        </div>

        <div class="flex flex-wrap gap-x-4 gap-y-1 text-text">
            <span v-if="book.archive_page_count !== null && book.archive_page_count >= 0">{{ book.archive_page_count }} pages</span>
            <span v-if="book.pages_changed !== null && book.pages_changed !== undefined" class="text-foam">
                {{ book.pages_changed }} page{{ book.pages_changed === 1 ? '' : 's' }} changed
            </span>
            <span v-if="book.detection_checked_at">
                Check found: {{ book.detected_methods?.length
                    ? book.detected_methods.map(method => `${stageLabel(method)} (${book.detected_page_counts?.[method] ?? 0} pages)`).join(', ')
                    : 'nothing reliable, left unchanged' }}
            </span>
        </div>

        <div class="flex flex-wrap gap-2">
            <span v-for="stage in shownStages" :key="stage.stage" class="rounded border px-2 py-0.5"
                :class="{
                    'text-foam border-foam': stage.state === 'completed',
                    'text-love border-love': stage.state === 'failed',
                    'text-gold border-gold': stage.state === 'running' || stage.state === 'passed',
                    'text-subtle border-overlay': !['completed', 'failed', 'running', 'passed'].includes(stage.state)
                }">
                {{ stageLabel(stage.stage) }}: {{ stageStatus(stage) }}
            </span>
        </div>

        <details v-if="book.finalization.length || book.started_at" class="text-subtle">
            <summary class="cursor-pointer">Timing details</summary>
            <div class="mt-1 space-y-0.5">
                <div v-if="book.started_at">Started {{ formatLocalTimestamp(book.started_at) }}</div>
                <div v-if="book.completed_at">Finished {{ formatLocalTimestamp(book.completed_at) }}</div>
                <div v-for="stage in shownStages.filter(item => item.started_at)" :key="`t-${stage.stage}`">
                    {{ stageLabel(stage.stage) }}: started {{ formatLocalTimestamp(stage.started_at!) }}
                    <template v-if="stage.passed_at"> · finished {{ formatLocalTimestamp(stage.passed_at) }}</template>
                </div>
                <div v-for="phase in book.finalization" :key="phase.phase">
                    {{ finalizationLabel(phase.phase) }}: {{ phase.state }}
                    <template v-if="phase.duration_seconds !== null"> · {{ formatDuration(phase.duration_seconds) }}</template>
                </div>
            </div>
        </details>

        <p v-if="book.last_error" class="break-all" :class="book.state === 'skipped' ? 'text-subtle' : 'text-love'">{{ book.last_error }}</p>
    </div>
</template>

<script setup lang="ts">
import { computed } from 'vue';
import type { LibraryBookProgress } from '@/services/api';
import {
    bookTitle, finalizationLabel, formatDuration, formatLocalTimestamp, stageLabel, stageStatus
} from '@/services/backlogFormat';

// hideTitle: the caller already shows the title (the "Now processing" box).
const props = defineProps<{ book: LibraryBookProgress; hideTitle?: boolean }>();

// Unselected methods with no history are noise on every card.
const shownStages = computed(() => props.book.stages.filter(
    (stage) => stage.state !== 'not_selected' || stage.recorded_tag
));

const stateLabel = computed(() => ({
    processing: 'Processing', completed: 'Completed', failed: 'Failed', quarantined: 'Moved to issues',
    skipped: 'Skipped', queued: 'Queued', held: 'Held'
} as Record<string, string>)[props.book.state] ?? props.book.state);
</script>
