<script setup lang="ts">
import { computed, h, type VNode } from 'vue';
import RawOutput from '@/components/chat/tools/RawOutput.vue';
import TraceBlobImage from '@/components/TraceBlobImage.vue';
import { useI18n } from '@/i18n';
import { AppButton, Badge, ExpansionPanel, Toolbar, icons, useSnackbar } from '@/ui';

const props = defineProps<{ title: string; value: unknown; incomplete?: boolean }>();
const { t } = useI18n();
const snackbar = useSnackbar();
/** A ``{"$blob": ...}`` object as it stands in the formatted text (``JSON.stringify`` keeps insertion order). */
const BLOB_IN_TEXT = /"\$blob": "([0-9a-f]+)",\n\s*"mime": "([^"]*)",\n\s*"size": (\d+)/g;
/** The same, without the ``g`` flag: ``test`` on a global regex moves ``lastIndex``, which ``matchAll`` then starts from. */
const HAS_BLOB = /"\$blob": "([0-9a-f]+)",\n\s*"mime": "([^"]*)",\n\s*"size": (\d+)/;

interface BlobRef { id: string; mime: string; size: number }

/** Every ``$ref`` in a payload, with the path it stands at, so each is spelled out once above the text. */
function refsIn(value: unknown, path = '', out: { path: string; target: string }[] = []): { path: string; target: string }[] {
  if (Array.isArray(value)) value.forEach((item, index) => refsIn(item, `${path}[${index}]`, out));
  else if (value && typeof value === 'object') {
    for (const [key, item] of Object.entries(value)) {
      if (key === '$ref' && typeof item === 'string') out.push({ path: path.replace(/\.body$/, ''), target: item });
      else refsIn(item, path ? `${path}.${key}` : key, out);
    }
  }
  return out;
}

/** The text cut at each image reference, so an image can stand in the text where the reference was. */
interface Segment { text: string; blob?: BlobRef }
function segments(text: string): Segment[] {
  const out: Segment[] = [];
  let last = 0;
  for (const match of text.matchAll(BLOB_IN_TEXT)) {
    const at = match.index ?? 0;
    // The reference is printed over several indented lines; cut from its opening brace to its closing one.
    const open = text.lastIndexOf('{', at);
    const close = text.indexOf('}', at);
    out.push({ text: text.slice(last, open) });
    out.push({ text: '', blob: { id: match[1], mime: match[2], size: Number(match[3]) } });
    last = close + 1;
  }
  out.push({ text: text.slice(last) });
  return out;
}

/**
 * The payload as ``RawOutput`` runs of the same class with an image where each reference stood.
 * The copy button still copies ``text`` — the references included, so what is copied is what is stored.
 */
function render(text: string): VNode[] {
  if (!HAS_BLOB.test(text)) return [h(RawOutput, { text, tabindex: '0', 'aria-label': props.title })];
  return segments(text).map((part, index) =>
    part.blob
      ? h(TraceBlobImage, { key: `blob-${index}`, id: part.blob.id, mime: part.blob.mime, size: part.blob.size })
      : h('pre', { key: `text-${index}`, class: 'raw-output app-scroll app-scroll-chain app-scroll-auto type-body-small payload-part', tabindex: '0', 'aria-label': props.title }, part.text),
  );
}

function format(value: unknown): string {
  if (typeof value === 'string') {
    try { return JSON.stringify(JSON.parse(value), null, 2); } catch { return value; }
  }
  if (value && typeof value === 'object' && 'body' in value && typeof value.body === 'string') {
    const { body, ...metadata } = value;
    return `${JSON.stringify(metadata, null, 2)}\n\n${format(body)}`;
  }
  if (value && typeof value === 'object' && '$ref' in value) {
    return `${JSON.stringify(value, null, 2)}\n\n${t('usage.bodyReference', { path: String(value.$ref) })}`;
  }
  if (value && typeof value === 'object' && 'request' in value && 'response_body' in value) {
    const { request, response_body, ...metadata } = value;
    return `${JSON.stringify(metadata, null, 2)}\n\n${t('usage.httpRequest')}:\n${format(request)}\n\n${t('usage.httpResponse')}:\n${format(response_body)}`;
  }
  return JSON.stringify(value, null, 2) ?? '';
}
const text = computed(() => format(props.value));
const parts = computed(() => render(text.value));
const refs = computed(() => refsIn(props.value));
async function copy() {
  try {
    await navigator.clipboard.writeText(text.value);
    snackbar.show(t('common.copied'));
  } catch {
    snackbar.error(t('usage.payloadCopyFailed'));
  }
}
</script>

<template>
  <ExpansionPanel :label="title" :icon="icons.FileText">
    <template #trailing><Badge v-if="incomplete" tone="warning" :value="t('usage.payloadIncomplete')" /></template>
    <div class="payload-content">
      <Toolbar>
        <template #end><AppButton variant="text" :icon="icons.Copy" @click="copy">{{ t('common.copy') }}</AppButton></template>
      </Toolbar>
      <p v-for="ref in refs" :key="ref.path" class="type-body-small muted ref-note">{{ ref.path }}: {{ t('usage.bodyReference', { path: ref.target }) }}</p>
      <template v-for="(part, index) in parts" :key="index">
        <component :is="part" />
      </template>
    </div>
  </ExpansionPanel>
</template>

<style scoped>
.payload-content { display: flex; flex-direction: column; gap: var(--app-space-2); min-width: 0; }
.ref-note { margin: 0; }
:deep(.payload-part) { margin: 0; }
</style>
