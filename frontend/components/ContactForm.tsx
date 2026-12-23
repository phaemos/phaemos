'use client';

import { useState, useRef } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { track } from '@/lib/analytics';
import { markContactSent } from '@/lib/contactSent';
import { Turnstile } from '@marsidev/react-turnstile';
import type { TurnstileInstance } from '@marsidev/react-turnstile';
import Button from '@/components/ui/Button';
import ErrorNotice from '@/components/ui/ErrorNotice';
import { Input, Textarea } from '@/components/ui/Input';

type Status = 'idle' | 'submitting' | 'success' | 'error';

export default function ContactForm() {
  const [name, setName]       = useState('');
  const [email, setEmail]     = useState('');
  const [subject, setSubject] = useState('');
  const [message, setMessage] = useState('');
  const [token, setToken]     = useState('');
  const [checkError, setCheckError] = useState('');
  const [expired, setExpired] = useState(false);
  const [status, setStatus]   = useState<Status>('idle');
  const [errorMsg, setErrorMsg] = useState('');

  const turnstileRef = useRef<TurnstileInstance>(null);
  const router = useRouter();

  const siteKey = process.env.NEXT_PUBLIC_TURNSTILE_SITE_KEY ?? '';
  const apiBase = process.env.NEXT_PUBLIC_API_URL ?? '';

  function checkFailed() {
    setToken('');
    setCheckError('Security check failed. You can email us at contact@phaemos.com instead.');
  }

  function checkExpired() {
    setToken('');
    setExpired(true);
  }

  function resetCheck() {
    // the server may have used the response even if the browser lost the reply
    setToken('');
    setExpired(false);
    turnstileRef.current?.reset();
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (status === 'submitting') return;

    // without a site key the widget is not shown, so there is no token to ask for;
    // the server decides whether that is allowed: development skips the check
    // and production refuses with a 503.
    if (siteKey && !token) {
      setCheckError('Complete the check above, then send.');
      return;
    }

    setStatus('submitting');
    setErrorMsg('');

    try {
      const res = await fetch(`${apiBase}/api/v1/contact`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, email, subject, message, turnstile_token: token }),
      });

      if (res.status === 204) {
        // the thank-you page is shown only after the API has accepted a message, which this mark tells it
        markContactSent();
        track('contact_message_sent');
        setStatus('success');
        setName('');
        setEmail('');
        setSubject('');
        setMessage('');
        resetCheck();
        router.push('/contact/sent');
      } else if (res.status === 422) {
        const data = await res.json().catch(() => ({}));
        // a validation error returns a list of objects, which cannot be rendered
        const detail = typeof data?.detail === 'string'
          ? data.detail
          : 'Some details were not accepted. Check the form and try again.';
        setErrorMsg(detail);
        setStatus('error');
        resetCheck();
      } else if (res.status === 503) {
        const data = await res.json().catch(() => ({}));
        setErrorMsg(
          typeof data?.detail === 'string'
            ? data.detail
            : 'The contact form is not available right now. Email contact@phaemos.com directly.',
        );
        setStatus('error');
        resetCheck();
      } else if (res.status === 429) {
        setErrorMsg('Too many messages sent. Wait an hour before trying again.');
        setStatus('error');
      } else {
        setErrorMsg('The message did not send. Try again or email contact@phaemos.com.');
        setStatus('error');
        resetCheck();
      }
    } catch {
      resetCheck();
      setErrorMsg('Could not reach the server. Check your connection and try again.');
      setStatus('error');
    }
  }

  if (status === 'success') {
    return (
      <div role="status" className="max-w-xl space-y-3">
        <h2 className="text-2xl font-semibold text-surface-900 dark:text-surface-50">Message sent</h2>
        <p className="text-surface-700 dark:text-surface-300">We will reply to the address you gave.</p>
        <Button variant="secondary" onClick={() => setStatus('idle')}>
          Send another message
        </Button>
      </div>
    );
  }

  const submitting = status === 'submitting';

  return (
    <form onSubmit={handleSubmit} className="max-w-xl space-y-5">
      <div className="grid grid-cols-1 gap-5 sm:grid-cols-2">
        <Input id="contact-name" label="Name" type="text" required autoComplete="name" value={name} onChange={e => setName(e.target.value)} />
        <Input id="contact-email" label="Email" type="email" required autoComplete="email" value={email} onChange={e => setEmail(e.target.value)} placeholder="you@example.com" hint="Only to reply to you." />
      </div>

      <Input id="contact-subject" label="Subject" type="text" required value={subject} onChange={e => setSubject(e.target.value)} />

      <Textarea id="contact-message" label="Message" required rows={6} value={message} onChange={e => setMessage(e.target.value)} className="resize-y" />

      {siteKey && (
        <div role="group" aria-label="Security check" className="space-y-2">
          <p id="contact-check" role="status" className="text-base text-surface-900 dark:text-surface-50">
            {checkError ? 'Security check incomplete.'
              : token ? 'Security check complete.'
              : expired ? 'The security check expired. Please wait for a new check.'
              : 'Security check in progress. You can send your message once it finishes.'}
          </p>
          <Turnstile
            ref={turnstileRef}
            siteKey={siteKey}
            onSuccess={(response) => {
              setToken(response);
              setCheckError('');
              setExpired(false);
            }}
            onError={checkFailed}
            onUnsupported={checkFailed}
            scriptOptions={{ onError: checkFailed }}
            onExpire={checkExpired}
            onTimeout={checkExpired}
            options={{ action: 'contact', theme: 'auto', size: 'compact' }}
          />
          {checkError && <ErrorNotice message={checkError} />}
        </div>
      )}

      {errorMsg && <ErrorNotice message={errorMsg} />}

      <p className="text-base text-surface-700 dark:text-surface-300">
        We receive your message by email. The API does not store it. Read our <Link href="/privacy" className="inline-flex min-h-[44px] min-w-[44px] items-center text-brand-700 underline underline-offset-2 hover:no-underline dark:text-brand-400">privacy notice</Link>.
      </p>

      <Button type="submit" pending={submitting} aria-describedby={siteKey ? 'contact-check' : undefined} disabled={!!siteKey && !token}>
        Send message
      </Button>
    </form>
  );
}
