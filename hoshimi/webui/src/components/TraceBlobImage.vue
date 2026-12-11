<script setup lang="ts">
import { onMounted, ref } from 'vue';
import { traceBlobUrl } from '@/api/queries/usage';
import { useI18n } from '@/i18n';
import { AppIcon, icons } from '@/ui';

/**
 * An inline image a stored payload refers to (``{"$blob": id, mime, size}``). The bytes live
 * once in ``trace_blobs``; this is the thumbnail that stands in for them inside a body, and the
 * ``data-view`` it carries lets ``useImageViewer`` open it at the window's size. A reference whose
 * image is gone (the calls that shared it were cleaned up) says so instead of showing a broken image.
 */
const props = defineProps<{ id: string; mime?: string; size?: number }>();
const { t } = useI18n();
const src = ref('');
const failed = ref(false);

function formatSize(bytes?: number): string {
  if (!bytes) return '';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

onMounted(async () => {
  try {
    src.value = await traceBlobUrl(props.id);
  } catch {
    failed.value = true;
  }
});
</script>

<template>
  <span class="blob-image" :class="{ broken: failed }">
    <img v-if="src && !failed" :src="src" :alt="t('usage.imageReference', { mime: props.mime ?? '', size: formatSize(props.size) })" :data-view="src" :data-alt="props.mime ?? ''" loading="lazy" />
    <span v-else-if="failed" class="blob-missing" role="img" :aria-label="t('usage.imageUnavailable')">
      <AppIcon :icon="icons.ImageOff" :size="18" />
      <span class="type-body-small">{{ t('usage.imageUnavailable') }}</span>
    </span>
    <span v-else class="blob-loading" role="img" :aria-label="t('common.loading')">
      <AppIcon :icon="icons.Image" :size="18" />
      <span class="type-body-small muted">{{ props.mime ?? '' }}{{ props.size ? ` · ${formatSize(props.size)}` : '' }}</span>
    </span>
  </span>
</template>

<style scoped>
.blob-image { display: inline-flex; max-width: 100%; vertical-align: middle; }
.blob-image img { max-width: 320px; max-height: 200px; border-radius: var(--md-sys-shape-corner-small); cursor: zoom-in; }
.blob-missing, .blob-loading { display: inline-flex; align-items: center; gap: var(--app-space-2); padding: var(--app-space-1) var(--app-space-2); border-radius: var(--md-sys-shape-corner-small, 8px); background: var(--md-sys-color-surface-container-high); color: var(--md-sys-color-on-surface-variant); }
</style>
