import { describe, expect, it } from 'vitest';
import { ApiError } from '@/api/client';
import { describeApiError, useSnackbar } from '@/ui/useSnackbar';
import { useNotifications } from '@/ui/useNotifications';

/**
 * The snackbar is a moment; the notification centre keeps what it said. What
 * matters here is that an error keeps more than its sentence on the way.
 */
describe('what a snackbar keeps', () => {
  it('shows the sentence in the bar, and the whole failure in the notice', () => {
    const snackbar = useSnackbar();
    const notifications = useNotifications();
    notifications.clear();
    const error = new ApiError(502, 'bad_gateway', 'upstream refused the request', { provider: 'minimax', status: 1004 });

    snackbar.error(error);

    // The bar gets one line, which is all that fits in it.
    expect(snackbar.state.queue[0].text).toBe('upstream refused the request');
    // The notice gets the status, the code and every field the server named.
    const kept = notifications.items.value[0];
    expect(kept.text).toBe('upstream refused the request');
    expect(kept.tone).toBe('error');
    expect(kept.detail).toContain('HTTP 502 · bad_gateway');
    expect(kept.detail).toContain('provider: minimax');
    expect(kept.detail).toContain('status: 1004');
    expect(kept.where).toBe('502 bad_gateway');
    snackbar.dismiss(snackbar.state.queue[0].id);
    notifications.clear();
  });

  it('keeps a plain message as a message, with nothing invented beside it', () => {
    const snackbar = useSnackbar();
    const notifications = useNotifications();
    notifications.clear();
    snackbar.show('Saved');
    const kept = notifications.items.value[0];
    expect(kept.text).toBe('Saved');
    expect(kept.tone).toBe('info');
    expect(kept.detail).toBeUndefined();
    expect(kept.where).toBeUndefined();
    snackbar.dismiss(snackbar.state.queue[0].id);
    notifications.clear();
  });

  it('describes an error whose detail is not a string without throwing', () => {
    const text = describeApiError(new ApiError(400, 'invalid_input', 'Invalid input', { errors: [{ loc: ['body', 'name'], msg: 'too long' }] }));
    expect(text).toContain('HTTP 400 · invalid_input');
    expect(text).toContain('too long');
  });
});
