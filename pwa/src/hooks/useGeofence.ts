import { useEffect, useRef } from 'react';
import { apiFetch } from '../api/client';
import { createGeofenceReporter, createObservationClock, type GraceState } from './geofenceReporter';
import { Capacitor, registerPlugin } from '@capacitor/core';
import { Geolocation } from '@capacitor/geolocation';

// Using 'any' type to avoid TS errors if the community package types don't exactly align.
const BackgroundGeolocation = registerPlugin<any>('BackgroundGeolocation');

/**
 * Web fallback for BackgroundGeolocation using navigator.geolocation.
 * Only used when the native Capacitor plugin is unavailable (i.e. running in a browser).
 */
const WebGeolocationFallback = {
  _nextId: 1,
  _watchers: new Map<string, number>(),

  addWatcher(
    _options: any,
    callback: (position: any, err: any) => void,
  ): Promise<string> {
    return new Promise((resolve, reject) => {
      if (!('geolocation' in navigator)) {
        reject(new Error('Geolocation API not available in this browser'));
        return;
      }
      const id = String(this._nextId++);
      const nativeId = navigator.geolocation.watchPosition(
        (pos) => {
          callback(
            {
              latitude: pos.coords.latitude,
              longitude: pos.coords.longitude,
              accuracy: pos.coords.accuracy,
              time: pos.timestamp,
            },
            null,
          );
        },
        (err) => {
          callback(null, err);
        },
        { enableHighAccuracy: true, maximumAge: 0, timeout: 30_000 },
      );
      this._watchers.set(id, nativeId);
      resolve(id);
    });
  },

  removeWatcher({ id }: { id: string }): void {
    const nativeId = this._watchers.get(id);
    if (nativeId != null) {
      navigator.geolocation.clearWatch(nativeId);
      this._watchers.delete(id);
    }
  },
};

interface LatLng {
  lat: number;
  lng: number;
}

interface Zone {
  id: string;
  name: string;
  polygon: LatLng[];
}

interface GeofenceConfig extends GraceState {
  server_time: string;
  polygon: LatLng[];
  zones?: Zone[];
  grace_period_seconds: number;
  buffer_meters: number;
}

function isPointInBufferedPolygon(point: LatLng, polygon: LatLng[], bufferMeters: number): boolean {
  // 1. Check if strictly inside
  let inside = false;
  for (let i = 0, j = polygon.length - 1; i < polygon.length; j = i++) {
    const xi = polygon[i].lat, yi = polygon[i].lng;
    const xj = polygon[j].lat, yj = polygon[j].lng;
    const intersect =
      yi > point.lng !== yj > point.lng &&
      point.lat < ((xj - xi) * (point.lng - yi)) / (yj - yi) + xi;
    if (intersect) inside = !inside;
  }
  if (inside) return true;

  // 2. Check distance to edges (accounting for buffer)
  if (bufferMeters <= 0) return false;
  const latRad = point.lat * Math.PI / 180;
  const bufferDegrees = bufferMeters / (111320 * Math.cos(latRad));
  const bufferDegreesSq = bufferDegrees * bufferDegrees;

  for (let i = 0, j = polygon.length - 1; i < polygon.length; j = i++) {
    const v = polygon[j];
    const w = polygon[i];
    const l2 = (w.lng - v.lng) ** 2 + (w.lat - v.lat) ** 2;
    let dx, dy;
    if (l2 === 0) {
      dx = point.lng - v.lng;
      dy = point.lat - v.lat;
    } else {
      let t = ((point.lng - v.lng) * (w.lng - v.lng) + (point.lat - v.lat) * (w.lat - v.lat)) / l2;
      t = Math.max(0, Math.min(1, t));
      dx = point.lng - (v.lng + t * (w.lng - v.lng));
      dy = point.lat - (v.lat + t * (w.lat - v.lat));
    }
    if (dx * dx + dy * dy <= bufferDegreesSq) {
      return true;
    }
  }

  return false;
}

function isInsideAnyZone(point: LatLng, cfg: GeofenceConfig): boolean {
  const buffer = cfg.buffer_meters || 0;
  if (cfg.zones && cfg.zones.length > 0) {
    return cfg.zones.some((z) => z.polygon.length >= 3 && isPointInBufferedPolygon(point, z.polygon, buffer));
  }
  if (cfg.polygon.length >= 3) {
    return isPointInBufferedPolygon(point, cfg.polygon, buffer);
  }
  return true; // No zones configured — don't trigger exit
}

interface UseGeofenceOpts {
  isCheckedIn: boolean;
  memberId: string;
  sessionId?: string | null;
  scannerId?: string | null;
  onCheckout?: () => void;
}

function getGeolocationProvider() {
  if (Capacitor.isNativePlatform()) {
    return BackgroundGeolocation;
  }
  console.log('[Geofence] Native plugin unavailable — using web geolocation fallback');
  return WebGeolocationFallback;
}

export function useGeofence({ isCheckedIn, memberId, sessionId, scannerId, onCheckout }: UseGeofenceOpts) {
  const onCheckoutRef = useRef(onCheckout);
  onCheckoutRef.current = onCheckout;

  useEffect(() => {
    if (!isCheckedIn || !memberId || !sessionId) return;
    const geo = getGeolocationProvider();
    const controller = new AbortController();
    let cancelled = false;
    let watcherId: string | undefined;
    let reporter: ReturnType<typeof createGeofenceReporter> | undefined;
    let pollTimer: ReturnType<typeof setInterval> | undefined;
    let polledDeadline: string | null = null;
    let configRetry: ReturnType<typeof setTimeout> | undefined;
    let reconcileTimer: ReturnType<typeof setTimeout> | undefined;
    let reconciling = false;
    let pendingReconciliation = false;
    let reconciliationGeneration = 0;
    let watcherGeneration = 0;
    let latestPositionAt = -Infinity;
    let outsideCount = 0;
    let firstReading = true;
    let permissionDeniedReported = false;
    let outsideConfirmed = false;

    function stopPolling() {
      if (pollTimer !== undefined) clearInterval(pollTimer);
      pollTimer = undefined;
    }

    function pollDuringGrace(state: GraceState) {
      if (polledDeadline === state.grace_deadline_at) return;
      polledDeadline = state.grace_deadline_at;
      stopPolling();
      if (state.grace_deadline_at === null) return;
      const interval = Math.max(1000, Math.min(15_000, state.grace_period_remaining_seconds * 1000 / 3));
      pollTimer = setInterval(() => onCheckoutRef.current?.(), interval);
    }

    async function removeWatcher(id: string) {
      try {
        await geo.removeWatcher({ id });
      } catch {
        console.warn('[Geofence] Failed to remove location watcher');
      }
    }

    async function loadConfig(timeoutMs: number) {
      const request = new AbortController();
      const abort = () => request.abort();
      controller.signal.addEventListener('abort', abort, { once: true });
      const timeout = setTimeout(abort, timeoutMs);
      try {
        if (controller.signal.aborted) throw new Error('Geofence session ended');
        const aborted = new Promise<never>((_, reject) => {
          request.signal.addEventListener('abort', () => reject(new Error('Geofence configuration request cancelled')), { once: true });
        });
        return await Promise.race([
          apiFetch<GeofenceConfig>(`/geofence/config?session_id=${encodeURIComponent(sessionId!)}`, { signal: request.signal }),
          aborted,
        ]);
      } finally {
        clearTimeout(timeout);
        controller.signal.removeEventListener('abort', abort);
      }
    }

    async function start() {
      const generation = ++watcherGeneration;
      const isCurrent = () => !cancelled && generation === watcherGeneration;
      let cfg: GeofenceConfig;
      let clock: ReturnType<typeof createObservationClock>;
      try {
        cfg = await loadConfig(30_000);
        if (!isCurrent()) return;
        if (cfg.session_id !== sessionId) throw new Error('Geofence session changed');
        clock = createObservationClock(cfg.server_time);
      } catch {
        if (!cancelled) {
          console.warn('[Geofence] Failed to load configuration');
          onCheckoutRef.current?.();
          configRetry = setTimeout(() => void start(), 5000);
        }
        return;
      }
      pollDuringGrace(cfg);
      const hasZones = (cfg.zones && cfg.zones.some((z) => z.polygon.length >= 3)) || cfg.polygon.length >= 3;
      if (!hasZones) {
        configRetry = setTimeout(() => void start(), 30_000);
        return;
      }
      let positionGeneration = 0;
      latestPositionAt = -Infinity;
      outsideCount = 0;
      firstReading = true;
      function observePosition(point: LatLng, accuracy: number, observedAt: number | undefined) {
        if (!isCurrent() || !Number.isFinite(point.lat) || !Number.isFinite(point.lng) || !Number.isFinite(accuracy)) return false;
        if (observedAt === undefined) {
          if (!pendingReconciliation) requestReconciliation();
          return false;
        }
        if (observedAt < latestPositionAt) return false;
        latestPositionAt = observedAt;
        const inside = isInsideAnyZone(point, cfg);
        if (inside) {
          outsideCount = 0;
          outsideConfirmed = false;
        } else if (!outsideConfirmed) {
          outsideCount++;
          if (outsideCount >= (firstReading ? 1 : 2)) outsideConfirmed = true;
        }
        firstReading = false;
        if (!inside && !outsideConfirmed) return false;
        const accepted = reporter?.observe({ latitude: point.lat, longitude: point.lng, accuracy_meters: accuracy, outside: !inside }, observedAt) ?? false;
        if (accepted && pendingReconciliation) {
          pendingReconciliation = false;
          if (reconcileTimer !== undefined) clearTimeout(reconcileTimer);
          reconcileTimer = undefined;
          void startWatcher();
        }
        return accepted;
      }

      function requestReconciliation() {
        if (!pendingReconciliation) {
          // Invalidate all callbacks from the old watcher before re-anchoring.
          // Keep its service alive until a replacement watcher is registered.
          positionGeneration++;
        }
        latestPositionAt = Math.max(latestPositionAt, clock.now());
        reporter?.discardPending();
        pendingReconciliation = true;
        reconciliationGeneration++;
        if (reconcileTimer !== undefined) clearTimeout(reconcileTimer);
        reconcileTimer = undefined;
        scheduleReconciliation();
      }

      function scheduleReconciliation() {
        if (!pendingReconciliation || !isCurrent() || reconcileTimer !== undefined || reconciling) return;
        const requestGeneration = reconciliationGeneration;
        reconcileTimer = setTimeout(async () => {
          reconcileTimer = undefined;
          reconciling = true;
          try {
            const updated = await loadConfig(10_000);
            if (!isCurrent() || !pendingReconciliation || requestGeneration !== reconciliationGeneration) return;
            if (updated.session_id !== sessionId) throw new Error('Geofence session changed');
            cfg = updated;
            clock.synchronize(cfg.server_time);
            pollDuringGrace(cfg);
            if (!(cfg.zones?.some((zone) => zone.polygon.length >= 3) || cfg.polygon.length >= 3)) return;
            const convertFresh = clock.beginFreshAcquisition();
            const fix = await Geolocation.getCurrentPosition({ enableHighAccuracy: true, maximumAge: 0, timeout: 5000 });
            if (pendingReconciliation && requestGeneration === reconciliationGeneration) {
              observePosition({ lat: fix.coords.latitude, lng: fix.coords.longitude }, fix.coords.accuracy, convertFresh(fix.timestamp));
            }
          } catch {
            if (!cancelled) console.warn('[Geofence] Fresh location unavailable');
          } finally {
            if (isCurrent()) reconciling = false;
            scheduleReconciliation();
          }
        }, 1000);
      }

      reporter = createGeofenceReporter({
        memberId, sessionId: sessionId!,
        initialState: cfg,
        now: clock.now,
        toServerTime: clock.toServerTime,
        report: (action, body, signal) => apiFetch<GraceState>(`/geofence/${action}`, {
          method: 'POST', body: JSON.stringify(body), signal,
        }),
        onState: (state) => {
          if (state.server_time) clock.synchronize(state.server_time);
          pollDuringGrace(state);
        },
        onReconcile: requestReconciliation,
        onFailure: () => {
          console.warn('[Geofence] Failed to report location transition');
          onCheckoutRef.current?.();
        },
      });
      outsideConfirmed = cfg.grace_deadline_at !== null;
      async function startWatcher() {
        const positionEpoch = ++positionGeneration;
        const previousWatcher = watcherId;
        try {
          const id = await geo.addWatcher({
            backgroundMessage: 'Meridian is tracking your shop attendance.',
            backgroundTitle: 'Meridian Tracking Active',
            requestPermissions: true,
            stale: false,
            distanceFilter: 10,
          }, (position: any, err: any) => {
            if (!isCurrent() || positionEpoch !== positionGeneration || pendingReconciliation) return;
            if (err) {
              console.warn('[Geofence] Location unavailable');
              if ((err.code === 1 || err.code === 'NOT_AUTHORIZED') && !permissionDeniedReported) {
                permissionDeniedReported = true;
                apiFetch('/geofence/location-denied', {
                  method: 'POST', body: JSON.stringify({ member_id: memberId, session_id: sessionId }),
                  signal: controller.signal,
                }).catch(() => console.warn('[Geofence] Failed to report permission denial'));
              }
              return;
            }
            if (!position) return;
            observePosition({ lat: position.latitude, lng: position.longitude }, position.accuracy ?? 10,
              typeof position.time === 'number' ? clock.fromDeviceTime(position.time) : undefined);
          });
          if (!isCurrent() || positionEpoch !== positionGeneration) await removeWatcher(id);
          else {
            watcherId = id;
            if (previousWatcher !== undefined) await removeWatcher(previousWatcher);
          }
        } catch {
          if (isCurrent() && positionEpoch === positionGeneration) {
            console.warn('[Geofence] Failed to start location watcher');
            watcherGeneration++;
            reporter?.stop();
            pendingReconciliation = false;
            if (reconcileTimer !== undefined) clearTimeout(reconcileTimer);
            reconcileTimer = undefined;
            reconciling = false;
            if (previousWatcher !== undefined) void removeWatcher(previousWatcher);
            watcherId = undefined;
            configRetry = setTimeout(() => void start(), 5000);
          }
        }
      }
      await startWatcher();
    }

    void start();
    return () => {
      cancelled = true;
      controller.abort();
      reporter?.stop();
      stopPolling();
      if (configRetry !== undefined) clearTimeout(configRetry);
      if (reconcileTimer !== undefined) clearTimeout(reconcileTimer);
      if (watcherId !== undefined) void removeWatcher(watcherId);
    };
  }, [isCheckedIn, memberId, sessionId, scannerId]);
}
