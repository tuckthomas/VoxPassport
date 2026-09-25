const listeners = new Set<() => void>();

export function notifyVoiceProfilesChanged() {
  listeners.forEach((listener) => listener());
}

export function subscribeVoiceProfilesChanged(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
