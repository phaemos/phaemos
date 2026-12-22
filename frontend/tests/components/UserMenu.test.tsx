import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import UserMenu from '@/components/shell/UserMenu';

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn(), refresh: vi.fn() }),
  usePathname: () => '/dashboard',
}));

// WCAG 2.5.3 label in name: the account button's accessible name must contain the words it shows, in the same order, so a
// person using speech input can say what they see. axe found the name and the visible text apart in the browser suite.
// the words drawn on screen: the button's text without the parts kept for screen readers (the plain sr-only class, not
// the one that applies at some widths only) and without the parts hidden from them
function visibleText(button: HTMLElement): string {
  const copy = button.cloneNode(true) as HTMLElement;
  copy.querySelectorAll('.sr-only, [aria-hidden="true"]').forEach((el) => el.remove());
  return (copy.textContent ?? '').replace(/\s+/g, ' ').trim();
}

describe('UserMenu', () => {
  it('names the account button with every word it shows', () => {
    render(<UserMenu user={{ email: 'e2e@example.com', name: 'Ada Lovelace', role: 'admin' }} />);
    const button = screen.getByRole('button', { name: /^Account menu for/ });
    expect(visibleText(button)).toBe('Ada Lovelace Admin');
    expect(screen.getByRole('button', { name: `Account menu for ${visibleText(button)}` })).toBe(button);
  });

  it('keeps the words in front of the name for screen readers only', () => {
    render(<UserMenu user={{ email: 'e2e@example.com', name: 'Ada Lovelace', role: 'admin' }} />);
    const button = screen.getByRole('button', { name: /^Account menu for/ });
    const prefix = Array.from(button.querySelectorAll('span')).find((el) => el.textContent === 'Account menu for');
    expect(prefix?.classList.contains('sr-only')).toBe(true);
  });

  it('falls back to the email when there is no name', () => {
    render(<UserMenu user={{ email: 'e2e@example.com', name: null, role: 'viewer' }} />);
    expect(screen.getByRole('button', { name: 'Account menu for e2e@example.com Viewer' })).toBeTruthy();
  });
});
