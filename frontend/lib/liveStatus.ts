// what hooks/useWebSocketTelemetry.ts tells the page about the live socket, kept apart from React so the tests can load it. The page
// shows a LiveStatus: { state: 'live' | 'reconnecting' | 'stopped', reason }. 'stopped' carries a sentence that says why and it is true:
// the session ended, the API refused the socket or the retries were used up after MAX_TRIES. onStatusChange gets the finer WsStatus.
import { MAX_TRIES, type LiveState, type StopReason } from './liveSocket.ts';

export type WsStatus = 'connecting' | 'open' | 'closed' | 'auth_failed' | 'unavailable';

export type LiveStatus =
  | { state: 'live'; reason: null }
  | { state: 'reconnecting'; reason: null }
  | { state: 'stopped'; reason: string };

export const STOPPED_REASONS: Record<StopReason, string> = {
  session: 'Your session has ended, so live updates stopped. Sign in again to get them back.',
  refused: 'The API refused live updates for this machine. The page still refreshes its readings on its own.',
  retries: `Live updates stopped after ${MAX_TRIES} tries to reconnect. The page still refreshes its readings on its own.`,
  frame: 'Live updates could not start. The page still refreshes its readings on its own.',
};

export function liveStatusOf(state: LiveState): LiveStatus {
  if (state.state === 'live') return { state: 'live', reason: null };
  if (state.state === 'reconnecting') return { state: 'reconnecting', reason: null };
  return { state: 'stopped', reason: STOPPED_REASONS[state.why] };
}

export function wsStatusOf(state: LiveState): WsStatus {
  if (state.state === 'live') return 'open';
  if (state.state === 'reconnecting') return 'connecting';
  return state.why === 'retries' ? 'unavailable' : 'auth_failed';
}

