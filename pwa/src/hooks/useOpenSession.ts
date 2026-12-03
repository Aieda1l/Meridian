import { useCallback, useEffect, useRef, useState } from 'react';
import { apiFetch } from '../api/client';
import { useToast } from '../context/ToastContext';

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
  const requestId = useRef(0);
  const activeMember = useRef(memberId);
  activeMember.current = memberId;

  const fetchOpenSession = useCallback(async () => {
    if (!memberId || activeMember.current !== memberId) return;
    const request = ++requestId.current;
    try {
      const data = await apiFetch<{ items: OpenSession[] }>(
        `/members/${memberId}/sessions?status=open&page_size=1`,
      );
      if (request !== requestId.current || activeMember.current !== memberId) return;
      const session = data.items[0] ?? null;
      if (previous.current?.memberId === memberId && previous.current.session && !session) {
        toastRef.current.warning('You were automatically checked out.');
      }
      const current = { memberId, session };
      previous.current = current;
      setAttendance(current);
    } catch {
      // A transient API failure does not establish that attendance ended.
    }
  }, [memberId]);

  useEffect(() => {
    if (!memberId) return;
    void fetchOpenSession();
    const id = setInterval(fetchOpenSession, 30_000);
    return () => {
      clearInterval(id);
      requestId.current++;
      previous.current = undefined;
      setAttendance(undefined);
    };
  }, [memberId, fetchOpenSession]);

  return {
    openSession: attendance?.memberId === memberId ? attendance?.session ?? null : null,
    fetchOpenSession,
  };
}
