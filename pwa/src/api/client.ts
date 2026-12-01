import { authStorageKeys, createApiClient } from '../../../shared/auth-client/apiClient';
import { Capacitor } from '@capacitor/core';

const API_BASE = import.meta.env.VITE_API_URL || '';

export const { tokenKey, userKey } = authStorageKeys('member');
localStorage.removeItem('access_token');
localStorage.removeItem('meridian_user');
export const { apiFetch, apiRequest, authLock } = createApiClient(
  API_BASE, 'member', tokenKey, userKey, '/login', Capacitor.isNativePlatform(),
);

// Notifications
export interface NotificationItem {
  id: string;
  recipient_id: string;
  notification_type: string;
  title: string;
  body: string;
  is_read: boolean;
  related_session_id: string | null;
  detail: Record<string, unknown> | null;
  created_at: string;
}

export interface NotificationPage {
  items: NotificationItem[];
  total: number;
  unread_count: number;
  page: number;
  page_size: number;
}

export const getNotifications = (page = 1, pageSize = 20) =>
  apiFetch<NotificationPage>(`/notifications?page=${page}&page_size=${pageSize}`);

export const getUnreadCount = () =>
  apiFetch<{ count: number }>('/notifications/unread-count');

export const markNotificationRead = (id: string) =>
  apiFetch(`/notifications/${id}/read`, { method: 'PATCH' });

export const markAllNotificationsRead = () =>
  apiFetch('/notifications/mark-all-read', { method: 'POST' });
