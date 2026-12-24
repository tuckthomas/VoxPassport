import { useCallback, useEffect, useRef, useState } from 'react';
import type { VoiceConversionResponse, VoiceProfile } from '@/api/contracts';
import type { VoxPassportApi } from '@/api/client';
import { useVoxPassportApi } from '@/api/useVoxPassportApi';
import { subscribeVoiceProfilesChanged } from '@/api/voiceProfileEvents';
import { useRuntimeTarget } from '@/config/RuntimeTargetContext';

export type VoiceConversionState = ReturnType<typeof useVoiceConversion>;

/** The runtime's voice conversion state, refreshed quickly while something is happening. */
export function useVoiceConversion() {
  const api = useVoxPassportApi();
  const target = useRuntimeTarget();
  const [status, setStatus] = useState<VoiceConversionResponse | null>(null);
  const [profiles, setProfiles] = useState<VoiceProfile[]>([]);
  const [profileId, setProfileId] = useState<string | null>(null);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  // A refresh that started before an action must not put the older state back.
  const actions = useRef(0);

  const quick = Boolean(status?.live.active || status?.providers.some((provider) => provider.install?.phase === 'downloading'));

  useEffect(() => {
    if (!target.ready || busy) return;
    let cancelled = false;
    const refresh = () => {
      const started = actions.current;
      void api.voiceConversion()
        .then((next) => { if (!cancelled && started === actions.current) setStatus(next); })
        .catch((next) => { if (!cancelled) setError(message(next)); });
    };
    refresh();
    const timer = setInterval(refresh, quick ? 1000 : 5000);
    return () => { cancelled = true; clearInterval(timer); };
  }, [api, target.ready, quick, busy]);

  useEffect(() => {
    if (!target.ready) return;
    let cancelled = false;
    const refresh = () => void api.voiceProfiles()
      .then((next) => { if (!cancelled) setProfiles(next.profiles.filter((profile) => profile.has_audio)); })
      .catch((next) => { if (!cancelled) setError(message(next)); });
    refresh();
    const unsubscribe = subscribeVoiceProfilesChanged(refresh);
    return () => { cancelled = true; unsubscribe(); };
  }, [api, target.ready]);

  const run = useCallback(async (name: string, action: (api: VoxPassportApi) => Promise<VoiceConversionResponse>) => {
    actions.current += 1;
    setBusy(name);
    setError('');
    try {
      setStatus(await action(api));
    } catch (next) {
      setError(message(next));
    } finally {
      actions.current += 1;
      setBusy('');
    }
  }, [api]);

  const available = (id: string | null | undefined) => profiles.some((profile) => profile.profile_id === id) ? id : null;
  const chosenProfileId = available(profileId)
    ?? available(status?.selection.profile_id)
    ?? profiles.find((profile) => profile.is_active)?.profile_id
    ?? profiles[0]?.profile_id
    ?? null;

  return { status, profiles, profileId: chosenProfileId, setProfileId, busy, error, run };
}

function message(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}
