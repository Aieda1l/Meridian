import { useCallback, useEffect, useRef, useState } from 'react';
import { apiFetch } from '../api/client';
import { useToast } from '../context/ToastContext';
import { createOpenSessionPoller } from './openSessionPoller';

export interface OpenSession {
  id: string;
  check_in_at: string;
  scanner_id: string | null;
  status: string;
}

export function useOpenSession(memberId: string | undefined) {
  const { toast } = useToast();
  const toastRef = useRef(toast);
  toastRef.current = toast;
  const [attendance, setAttendance] = useState<{ memberId: string; session: OpenSession | null }>();
  const previous = useRef<typeof attendance>();
  const pollerRef = useRef<{ memberId: string; poller: ReturnType<typeof createOpenSessionPoller<{ items: OpenSession[] }>> }>();
  const activeMember = useRef(memberId);
  activeMember.current = memberId;

  const fetchOpenSession = useCallback(async () => {
    const current = pollerRef.current;
    if (current && current.memberId === memberId && activeMember.current === memberId) {
      await current.poller.refresh();
    }
  }, [memberId]);

  const pollOpenSession = useCallback(() => {
    const current = pollerRef.current;
    if (current && current.memberId === memberId && activeMember.current === memberId) {
      void current.poller.poll();
    }
  }, [memberId]);

  useEffect(() => {
    if (!memberId) return;
    const poller = createOpenSessionPoller(
      (signal) => apiFetch<{ items: OpenSession[] }>(`/members/${memberId}/sessions?status=open&page_size=1`, { signal }),
      (data) => {
        if (activeMember.current !== memberId) return;
        const session = data.items[0] ?? null;
        if (previous.current?.memberId === memberId && previous.current.session && !session) {
          toastRef.current.warning('You were automatically checked out.');
        }
        const current = { memberId, session };
        previous.current = current;
        setAttendance(current);
      },
    );
    pollerRef.current = { memberId, poller };
    void poller.poll();
    const id = setInterval(poller.poll, 30_000);
    return () => {
      clearInterval(id);
      poller.stop();
      pollerRef.current = undefined;
      previous.current = undefined;
      setAttendance(undefined);
    };
  }, [memberId]);

  return {
    openSession: attendance?.memberId === memberId ? attendance?.session ?? null : null,
    fetchOpenSession,
    pollOpenSession,
  };
}
