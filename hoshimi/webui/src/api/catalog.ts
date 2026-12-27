/** Provider-sized catalogue updates shared by every model picker. */
import { useQuery, useQueryClient } from '@tanstack/vue-query';
import { watch } from 'vue';
import { ApiError } from '@/api/client';
import { keys } from '@/api/queries/keys';
import { readEventStream } from '@/api/sse';
import type { S } from '@/api/types';
import { useI18n } from '@/i18n';
import { useNotifications } from '@/ui/useNotifications';

export interface CatalogSnapshot {
  levels: S['EffortOption'][];
  providers: S['CatalogProvider'][];
  done: boolean;
}

/** A callable ID that keeps the channel even when another channel has the same model. */
export const modelKey = (model: Pick<S['ModelSpecObject'], 'provider' | 'id'>): string =>
  !model.provider || model.id.startsWith(`${model.provider}/`) ? model.id : `${model.provider}/${model.id}`;

/** Older conversations and settings can still carry bare upstream model IDs. */
export function findModelSpec(models: S['ModelSpecObject'][], id: string | null): S['ModelSpecObject'] | undefined {
  if (!id) return undefined;
  const qualified = models.find((model) => modelKey(model) === id);
  if (qualified) return qualified;
  const separator = id.indexOf('/');
  if (separator > 0 && models.some((model) => model.provider === id.slice(0, separator))) {
    const provider = id.slice(0, separator);
    const rows = models.filter((model) => model.provider === provider);
    const exact = rows.find((model) => model.id === id);
    if (exact) return exact;
    const parts = id.split('/');
    if (parts.length > 2) {
      // Saved under account scope, listed in provider scope: drop the
      // account segment and match that provider's pooled row.
      const pooled = `${provider}/${parts.at(-1)}`;
      return rows.find((model) => modelKey(model) === pooled);
    }
    // Saved under provider scope, listed in account scope: any account
    // row of the same model shows it; requests still pick pool-wide.
    const tail = id.slice(separator + 1);
    return rows.find((model) => model.id.split('/').length > 2 && model.id.split('/').at(-1) === tail);
  }
  return models.find((model) => model.id === id || (!!model.provider && modelKey(model) === `${model.provider}/${id}`));
}

export function catalogSpecs(snapshot: CatalogSnapshot): S['ModelSpecList'] {
  const seen = new Set<string>();
  return {
    levels: snapshot.levels,
    data: snapshot.providers.flatMap((p) => p.data).filter((model) => {
      const key = modelKey(model);
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    }),
  };
}

export async function readCatalog(onUpdate: (snapshot: CatalogSnapshot) => void, signal?: AbortSignal): Promise<CatalogSnapshot> {
  let snapshot: CatalogSnapshot | undefined;
  try {
    await readEventStream('/api/v1/catalog/stream', {
      signal,
      onEvent: (raw) => {
        const event = raw as S['CatalogEvent'];
        if (event.type === 'snapshot') {
          snapshot = { levels: event.levels, providers: event.providers, done: false };
        } else if (event.type === 'provider' && snapshot && event.provider) {
          const update = event.provider;
          snapshot = { ...snapshot, providers: snapshot.providers.map((p) => (p.id === update.id ? update : p)) };
        } else if (event.type === 'done' && snapshot && !snapshot.providers.some((p) => p.status === 'loading')) {
          snapshot = { ...snapshot, done: true };
        } else {
          throw new ApiError(0, 'catalog_failed', 'Invalid catalogue stream');
        }
        onUpdate(snapshot);
        return snapshot.done;
      },
    });
  } catch (error) {
    if (error instanceof ApiError && error.code === 'stream_failed') throw new ApiError(error.status, 'catalog_failed', error.message);
    throw error;
  }
  if (snapshot?.done) return snapshot;
  throw new ApiError(0, 'catalog_interrupted', 'The catalogue stream ended before all providers reported');
}

export function useCatalog<T = CatalogSnapshot>(select?: (data: CatalogSnapshot) => T) {
  const qc = useQueryClient();
  const query = useQuery({
    queryKey: keys.catalog,
    queryFn: ({ signal }) => readCatalog((snapshot) => qc.setQueryData(keys.catalog, snapshot), signal),
    select,
    staleTime: 30_000,
    // Retrying a broken transport automatically can hide a partial catalogue.
    // Keep it visible and let the operator explicitly retry.
    retry: false,
  });
  // A provider whose catalogue failed is news the operator has to act on, and it
  // used to be a bar across the top of every page that reads the catalogue,
  // taking space from those pages. Each failure is recorded once (a repeat
  // refreshes the same entry) and can be read from the notification button
  // afterwards; a provider that recovers has its notice withdrawn.
  const notify = useNotifications();
  const { t } = useI18n();
  const reportCatalogue = (snapshot: CatalogSnapshot | undefined, failed: boolean) => {
    for (const provider of snapshot?.providers ?? []) {
      const broken = provider.status === 'failed' || provider.status === 'timeout';
      if (!broken) {
        notify.resolve(`catalog:${provider.id}`);
        continue;
      }
      notify.push(t('catalog.failed', { providers: provider.id }), { tone: 'warning', source: 'catalog', key: `catalog:${provider.id}`, actionLabel: t('common.retry'), action: () => void query.refetch() });
    }
    if (failed) notify.push(t('catalog.interrupted'), { tone: 'error', source: 'catalog', key: 'catalog:stream', actionLabel: t('common.retry'), action: () => void query.refetch() });
    else notify.resolve('catalog:stream');
  };
  watch(
    () => [query.data.value, query.isError.value] as const,
    () => reportCatalogue(query.data.value as CatalogSnapshot | undefined, query.isError.value),
    { immediate: true },
  );
  return query;
}
