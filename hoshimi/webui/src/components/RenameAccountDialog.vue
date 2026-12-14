<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { useRenameAccount } from '@/api/queries/channels';
import { useI18n } from '@/i18n';
import { AppButton, AppDialog, TextField, useSnackbar } from '@/ui';

/**
 * What the operator calls one account.
 *
 * A label, not an identifier: the account keeps its id, its credential and its
 * place in every balance row. Offered for a sign-in account as well, because
 * renaming is not editing the credential and a sign-in has none to edit.
 */
const props = defineProps<{ provider: string; account: string; name: string; id: string }>();
const open = defineModel<boolean>('open', { default: false });
const { t } = useI18n();
const snackbar = useSnackbar();
const rename = useRenameAccount();
const draft = ref('');
watch(open, (value) => {
  // Reopening starts from what the account is called now, not from the last
  // attempt someone abandoned.
  if (value) draft.value = props.name;
});

const label = computed(() => draft.value.trim());
const tooLong = computed(() => label.value.length > 64);

function save() {
  if (tooLong.value) return;
  rename.mutate(
    { provider: props.provider, account: props.account, name: label.value },
    {
      onSuccess: () => {
        open.value = false;
        snackbar.show(label.value ? t('channels.renamed', { name: label.value }) : t('channels.nameCleared'));
      },
      onError: (error) => snackbar.error((error as Error).message),
    },
  );
}
</script>

<template>
  <AppDialog v-model:open="open" :title="t('channels.renameTitle', { id })">
    <p class="type-body-medium muted help">{{ t('channels.renameHelp') }}</p>
    <TextField
      v-model="draft"
      :label="t('channels.accountName')"
      :placeholder="id"
      :error-text="tooLong ? t('channels.nameTooLong') : ''"
      @enter="save"
    />
    <template #actions>
      <AppButton variant="text" @click="open = false">{{ t('common.cancel') }}</AppButton>
      <AppButton variant="filled" :disabled="tooLong" :loading="rename.isPending.value" @click="save">{{ t('common.save') }}</AppButton>
    </template>
  </AppDialog>
</template>

<style scoped>
.help { margin: 0 0 var(--app-space-3); }
.muted { color: var(--md-sys-color-on-surface-variant); }
</style>
