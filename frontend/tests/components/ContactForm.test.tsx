import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useImperativeHandle, type Ref } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import ContactForm from '@/components/ContactForm';

const push = vi.fn();
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push, replace: vi.fn(), prefetch: vi.fn(), back: vi.fn(), refresh: vi.fn() }),
}));

// a stand-in for the Cloudflare widget with the same contract the form relies on: it calls onSuccess with a token,
// onExpire when the token lapses and onError when the check fails. Its ref exposes reset(). Buttons stand in for
// the visitor finishing the check, so a test can drive each callback.
const reset = vi.fn();
const TEST_SITE_KEY = crypto.randomUUID();
const responseToken = crypto.randomUUID();
vi.mock('@marsidev/react-turnstile', () => ({
  Turnstile: ({ ref, siteKey, options, onSuccess, onExpire, onError }: {
    ref?: Ref<{ reset: () => void }>;
    siteKey: string;
    options: { action: string };
    onSuccess?: (token: string) => void;
    onExpire?: () => void;
    onError?: () => void;
  }) => {
    useImperativeHandle(ref, () => ({ reset }));
    return (
      <div data-testid="turnstile" data-sitekey={siteKey} data-action={options.action}>
        <button type="button" onClick={() => onSuccess?.(responseToken)}>Pass the check</button>
        <button type="button" onClick={() => onExpire?.()}>Expire the check</button>
        <button type="button" onClick={() => onError?.()}>Fail the check</button>
      </div>
    );
  },
}));

function reply(status: number, body?: unknown): Response {
  return new Response(body === undefined ? null : JSON.stringify(body), {
    status,
    headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
  });
}

async function fillIn() {
  const user = userEvent.setup();
  // paste rather than type: one input event per field keeps the suite fast and the form only reads the final value
  const fields: [RegExp, string][] = [
    [/^Name/, 'Ada Lovelace'],
    [/^Email/, 'ada@example.com'],
    [/^Subject/, 'Pump vibration'],
    [/^Message/, 'The pump on line two hums at night.'],
  ];
  for (const [label, value] of fields) {
    await user.click(screen.getByLabelText(label));
    await user.paste(value);
  }
  return user;
}

const send = () => screen.getByRole('button', { name: 'Send message' });

// a send has finished when the button is no longer busy: a form left in 'submitting' ignores every later click
const expectReadyToSendAgain = () => expect(send().getAttribute('aria-busy')).toBeNull();

describe('ContactForm', () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    push.mockReset();
    reset.mockReset();
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://api.test');
  });

  describe('without a site key', () => {
    beforeEach(() => vi.stubEnv('NEXT_PUBLIC_TURNSTILE_SITE_KEY', ''));

    it('shows no widget and leaves the submit button usable', () => {
      render(<ContactForm />);
      expect(screen.queryByTestId('turnstile')).toBeNull();
      expect((send() as HTMLButtonElement).disabled).toBe(false);
    });

    it('sends with an empty token and leaves the decision to the API', async () => {
      fetchMock.mockResolvedValue(reply(204));
      render(<ContactForm />);
      const user = await fillIn();
      await user.click(send());
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
      const [url, init] = fetchMock.mock.calls[0];
      expect(url).toBe('http://api.test/api/v1/contact');
      expect(JSON.parse(init.body)).toEqual({
        name: 'Ada Lovelace',
        email: 'ada@example.com',
        subject: 'Pump vibration',
        message: 'The pump on line two hums at night.',
        turnstile_token: '',
      });
    });

    it('announces the API refusing a form that has no check (503 in production)', async () => {
      fetchMock.mockResolvedValue(reply(503, { detail: 'The contact form is switched off.' }));
      render(<ContactForm />);
      const user = await fillIn();
      await user.click(send());
      expect((await screen.findByRole('alert')).textContent).toContain('The contact form is switched off.');
    });
  });

  describe('with a site key', () => {
    beforeEach(() => vi.stubEnv('NEXT_PUBLIC_TURNSTILE_SITE_KEY', TEST_SITE_KEY));

    it('renders the widget with the configured key', () => {
      render(<ContactForm />);
      expect(screen.getByTestId('turnstile').getAttribute('data-sitekey')).toBe(TEST_SITE_KEY);
      expect(screen.getByTestId('turnstile').getAttribute('data-action')).toBe('contact');
    });

    it('keeps submit disabled until a token exists and again once it expires', async () => {
      render(<ContactForm />);
      const user = await fillIn();
      expect((send() as HTMLButtonElement).disabled).toBe(true);
      await user.click(screen.getByRole('button', { name: 'Pass the check' }));
      expect((send() as HTMLButtonElement).disabled).toBe(false);
      await user.click(screen.getByRole('button', { name: 'Expire the check' }));
      expect((send() as HTMLButtonElement).disabled).toBe(true);
      expect(fetchMock).not.toHaveBeenCalled();
    });

    it('announces progress and expiry during keyboard use', async () => {
      render(<ContactForm />);
      const user = userEvent.setup();
      const status = screen.getByRole('status');
      expect(send().getAttribute('aria-describedby')).toBe(status.id);
      expect(status.textContent).toContain('Security check in progress');
      screen.getByRole('button', { name: 'Pass the check' }).focus();
      await user.keyboard('{Enter}');
      expect(status.textContent).toContain('Security check complete');
      await user.tab();
      await user.keyboard('{Enter}');
      expect(status.textContent).toContain('expired');
      expect((send() as HTMLButtonElement).disabled).toBe(true);
    });

    it('requires a fresh check after an unsuccessful send and keeps the draft', async () => {
      const user = await submitWith(reply(422));
      expect((send() as HTMLButtonElement).disabled).toBe(true);
      expect((screen.getByLabelText(/^Subject/) as HTMLInputElement).value).toBe('Pump vibration');
      await user.click(send());
      expect(fetchMock).toHaveBeenCalledTimes(1);
      await user.click(screen.getByRole('button', { name: 'Pass the check' }));
      expect((send() as HTMLButtonElement).disabled).toBe(false);
    });

    it('announces a failed check and keeps submit disabled', async () => {
      render(<ContactForm />);
      const user = userEvent.setup();
      await user.click(screen.getByRole('button', { name: 'Fail the check' }));
      expect(screen.getByRole('alert').textContent).toContain('Security check failed');
      expect((send() as HTMLButtonElement).disabled).toBe(true);
    });

    it('a check that fails after it had passed drops the old token', async () => {
      render(<ContactForm />);
      const user = userEvent.setup();
      await user.click(screen.getByRole('button', { name: 'Pass the check' }));
      expect((send() as HTMLButtonElement).disabled).toBe(false);
      await user.click(screen.getByRole('button', { name: 'Fail the check' }));
      expect((send() as HTMLButtonElement).disabled).toBe(true);
    });

    it('a scripted submit before the check passes sends nothing and says why', async () => {
      const { container } = render(<ContactForm />);
      fireEvent.submit(container.querySelector('form') as HTMLFormElement);
      expect((await screen.findByRole('alert')).textContent).toContain('Complete the check above, then send.');
      expect(fetchMock).not.toHaveBeenCalled();
    });

    async function submitWith(response: Response) {
      fetchMock.mockResolvedValue(response);
      render(<ContactForm />);
      const user = await fillIn();
      await user.click(screen.getByRole('button', { name: 'Pass the check' }));
      await user.click(send());
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
      const [url, init] = fetchMock.mock.calls[0];
      expect(url).toBe('http://api.test/api/v1/contact');
      expect(init.method).toBe('POST');
      expect(init.headers).toEqual({ 'Content-Type': 'application/json' });
      expect(JSON.parse(init.body).turnstile_token).toBe(responseToken);
      return user;
    }

    it('while a send is in flight the button is busy and a second press sends nothing', async () => {
      let answer: (r: Response) => void = () => undefined;
      fetchMock.mockImplementation(() => new Promise<Response>((resolve) => { answer = resolve; }));
      render(<ContactForm />);
      const user = await fillIn();
      await user.click(screen.getByRole('button', { name: 'Pass the check' }));
      await user.click(send());
      await waitFor(() => expect(send().getAttribute('aria-busy')).toBe('true'));
      await user.click(send());
      expect(fetchMock).toHaveBeenCalledTimes(1);
      answer(reply(204));
      await waitFor(() => expect(push).toHaveBeenCalledWith('/contact/sent'));
    });

    it('counts a sent message as a fixed event with nothing the visitor typed', async () => {
      const gtag = vi.fn();
      vi.stubGlobal('gtag', gtag);
      await submitWith(reply(204));
      await waitFor(() => expect(gtag).toHaveBeenCalledWith('event', 'contact_message_sent', {}));
      expect(gtag).toHaveBeenCalledTimes(1);
    });

    it('a failed send does not count as sent', async () => {
      const gtag = vi.fn();
      vi.stubGlobal('gtag', gtag);
      await submitWith(reply(500));
      await screen.findByRole('alert');
      expect(gtag).not.toHaveBeenCalled();
    });

    it('on 204 marks the send, resets the widget and goes to the thank-you page', async () => {
      await submitWith(reply(204));
      await waitFor(() => expect(push).toHaveBeenCalledWith('/contact/sent'));
      expect(window.sessionStorage.getItem('phaemos-contact-sent')).not.toBeNull();
      expect(reset).toHaveBeenCalledTimes(1);
      expect(screen.getByRole('status').textContent).toContain('Message sent');
      expect(screen.queryByRole('alert')).toBeNull();
    });

    it('on 422 with a sentence announces that sentence', async () => {
      await submitWith(reply(422, { detail: 'The email address is not valid.' }));
      expect((await screen.findByRole('alert')).textContent).toContain('The email address is not valid.');
      expect(push).not.toHaveBeenCalled();
      expect(reset).toHaveBeenCalledTimes(1);
      expectReadyToSendAgain();
    });

    it('on 422 with a list of field errors announces a plain sentence, not the raw list', async () => {
      await submitWith(reply(422, { detail: [{ loc: ['body', 'email'], msg: 'bad', type: 'value_error' }] }));
      const alert = await screen.findByRole('alert');
      expect(alert.textContent).toContain('Some details were not accepted. Check the form and try again.');
      expect(alert.textContent).not.toContain('value_error');
    });

    it('on 429 announces the wait and keeps the token, as the widget is not reset', async () => {
      await submitWith(reply(429, { detail: 'slow down' }));
      expect((await screen.findByRole('alert')).textContent).toContain('Too many messages sent. Wait an hour before trying again.');
      expect(reset).not.toHaveBeenCalled();
      expect(push).not.toHaveBeenCalled();
      expectReadyToSendAgain();
      // the token is kept, so Send is still usable without a new check
      expect((send() as HTMLButtonElement).disabled).toBe(false);
    });

    it.each([500, 413])('on any other status (%i) announces a general sentence and resets the widget', async (status) => {
      await submitWith(reply(status, { detail: 'internal' }));
      expect((await screen.findByRole('alert')).textContent).toContain(
        'The message did not send. Try again or email contact@phaemos.com.',
      );
      expect(reset).toHaveBeenCalledTimes(1);
      expect(push).not.toHaveBeenCalled();
      expectReadyToSendAgain();
    });

    it('on 503 without a sentence announces the fallback with the mailbox address', async () => {
      await submitWith(reply(503));
      expect((await screen.findByRole('alert')).textContent).toContain(
        'The contact form is not available right now. Email contact@phaemos.com directly.',
      );
      expect(reset).toHaveBeenCalledTimes(1);
      expectReadyToSendAgain();
    });

    it('announces a network failure', async () => {
      fetchMock.mockRejectedValue(new TypeError('offline'));
      render(<ContactForm />);
      const user = await fillIn();
      await user.click(screen.getByRole('button', { name: 'Pass the check' }));
      await user.click(send());
      expect((await screen.findByRole('alert')).textContent).toContain('Could not reach the server');
      expect(reset).toHaveBeenCalledTimes(1);
      expect((send() as HTMLButtonElement).disabled).toBe(true);
      expectReadyToSendAgain();
    });

    it('carries the error in words and a shape, not colour alone', async () => {
      await submitWith(reply(429));
      const alert = await screen.findByRole('alert');
      expect(alert.textContent?.trim().length).toBeGreaterThan(0);
      expect(alert.querySelector('svg')).not.toBeNull();
    });
  });
});
