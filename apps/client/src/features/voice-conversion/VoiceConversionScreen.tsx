import { useState } from 'react';
import { Pressable, StyleSheet, Switch, Text, View } from 'react-native';
import { useRouter } from 'expo-router';
import type { VoiceConversionOutput, VoiceConversionSettings } from '@/api/contracts';
import { Card } from '@/components/Card';
import { RaisedButton } from '@/components/RaisedButton';
import { Screen } from '@/components/Screen';
import { StatusLight } from '@/components/StatusLight';
import { colors } from '@/theme';
import { useVoiceConversion } from './useVoiceConversion';
import { VoiceConversionModels } from './VoiceConversionModels';

const OUTPUTS: { id: VoiceConversionOutput; label: string; detail: string }[] = [
  { id: 'virtual_microphone', label: 'Virtual microphone', detail: 'Zoom, Meet and Teams hear the converted voice.' },
  { id: 'monitor', label: 'My headphones', detail: 'Only you hear it, to try a voice. Use headphones, not speakers.' },
];

const SPEECH: { key: keyof VoiceConversionSettings; label: string; detail: string }[] = [
  { key: 'translated_outbound', label: 'My translated speech', detail: 'For translation services that speak in their own voice.' },
  { key: 'translated_inbound', label: 'Translated speech I hear', detail: 'Converts the other side of the call for you.' },
  { key: 'synthesized', label: 'Stock text to speech', detail: 'Cloned speech already has your voice, so it is never converted.' },
];

export default function VoiceConversionScreen() {
  const conversion = useVoiceConversion();
  const { status, profiles, profileId, setProfileId, busy, error, run } = conversion;
  const [output, setOutput] = useState<VoiceConversionOutput>('virtual_microphone');
  const router = useRouter();
  const live = status?.live;
  const active = Boolean(live?.active);
  const stream = live?.stream;
  const problem = error || live?.error?.message || stream?.error?.message || status?.error?.message;

  return (
    <Screen title="Voice Conversion" subtitle="Speak in a saved voice, live. Your words, timing and language stay the same.">
      <Card title="Live voice" subtitle={liveSubtitle(live?.state, live?.bypass, live?.output)} action={<StatusLight tone={live?.state === 'running' ? 'green' : live?.state === 'failed' ? 'red' : 'off'} size={10} />}>
        <View style={styles.choices}>
          {OUTPUTS.map((item) => (
            <Choice key={item.id} label={item.label} detail={item.detail} selected={(active ? live?.output : output) === item.id} disabled={active} onPress={() => setOutput(item.id)} />
          ))}
        </View>
        <View style={styles.actions}>
          <RaisedButton
            label={busy === 'start' ? 'Starting…' : busy === 'stop' ? 'Stopping…' : active ? 'Stop' : 'Start'}
            backgroundColor={active ? '#b8323a' : '#059669'}
            disabled={Boolean(busy) || !status?.configured}
            onPress={() => void (active ? run('stop', (api) => api.stopLiveVoiceConversion()) : run('start', (api) => api.startLiveVoiceConversion(output)))}
          />
          {live?.state === 'running' ? (
            <RaisedButton
              label={live.bypass ? 'Use the converted voice' : 'Send my own voice'}
              backgroundColor="#475569"
              disabled={Boolean(busy)}
              onPress={() => void run('bypass', (api) => api.setVoiceConversionBypass(!live.bypass))}
            />
          ) : null}
          <RaisedButton label="Audio devices" backgroundColor="#475569" onPress={() => router.push('/runtime' as never)} />
        </View>
        {status && !status.configured ? <Text style={styles.copy}>Choose a voice and a model below first.</Text> : null}
        {stream?.audio ? (
          <View style={styles.metrics}>
            <Metric label="Delay" value={live?.estimated_latency_ms != null ? `${Math.round(live.estimated_latency_ms)} ms` : '…'} />
            <Metric label={`Work per ${Math.round(stream.block_ms ?? 0)} ms`} value={stream.process_ms_p50 != null ? `${Math.round(stream.process_ms_p50)} ms` : '…'} />
            <Metric label="Runs on" value={stream.audio.execution === 'cpu' ? 'Processor' : 'Graphics card'} />
            <Metric label="Skipped" value={`${stream.dropped_blocks}`} />
            <Metric label="Gaps" value={`${stream.underruns}`} />
          </View>
        ) : null}
        {stream?.state === 'behind' ? <Text style={styles.warning}>This PC can’t keep up with the model, so some speech is being skipped. Try a lighter model.</Text> : null}
        {stream?.audio ? <Text style={styles.copy}>The delay doesn’t include your sound devices.</Text> : null}
        {problem ? <Text accessibilityRole="alert" style={styles.error}>{problem}</Text> : null}
      </Card>

      <Card title="Voice" subtitle="One saved voice works with every model. Your recording is never changed.">
        <View style={styles.choices}>
          {profiles.map((profile) => (
            <Choice key={profile.profile_id} label={profile.profile_name} detail={status?.selection.profile_id === profile.profile_id ? 'In use' : undefined} selected={profileId === profile.profile_id} disabled={active || Boolean(busy)} onPress={() => setProfileId(profile.profile_id)} />
          ))}
        </View>
        {!profiles.length ? <RaisedButton label="Create a voice profile" onPress={() => router.push('/voice-profiles' as never)} /> : null}
      </Card>

      <Card title="Models" subtitle="Each model downloads from its publisher to the runtime’s PC.">
        <VoiceConversionModels conversion={{ ...conversion, error: '' }} />
        {status?.loaded ? (
          <View style={styles.actions}>
            <RaisedButton label="Unload the model" backgroundColor="#475569" disabled={Boolean(busy) || active} onPress={() => void run('release', (api) => api.releaseVoiceConversion())} />
            {status.diagnostics?.memory_bytes ? <Text style={styles.copy}>Using {(status.diagnostics.memory_bytes / 2 ** 30).toFixed(1)} GB of memory</Text> : null}
          </View>
        ) : null}
      </Card>

      <Card title="Also convert" subtitle="Off unless you turn it on. Each one adds delay. A change to translated speech applies the next time you start live translation.">
        {SPEECH.map((item) => (
          <View key={item.key} style={styles.setting}>
            <View style={styles.settingCopy}>
              <Text style={styles.label}>{item.label}</Text>
              <Text style={styles.copy}>{item.detail}</Text>
            </View>
            <Switch
              accessibilityLabel={item.label}
              value={Boolean(status?.selection[item.key])}
              disabled={Boolean(busy) || !status?.configured}
              onValueChange={(value) => void run('settings', (api) => api.updateVoiceConversionSettings({ [item.key]: value }))}
            />
          </View>
        ))}
      </Card>
    </Screen>
  );
}

function liveSubtitle(state?: string, bypass?: boolean, output?: VoiceConversionOutput | null): string {
  if (state === 'running' && output === 'monitor') return bypass ? 'You hear your own voice.' : 'You hear your converted voice.';
  if (state === 'running') return bypass ? 'Your own voice is going out.' : 'Your converted voice is going out.';
  if (state === 'opening') return 'Loading the model…';
  if (state === 'failed') return 'Stopped. Nothing is being sent.';
  return 'Microphone, conversion, then the output you choose. Translation is not used.';
}

function Choice({ label, detail, selected, disabled, onPress }: { label: string; detail?: string; selected: boolean; disabled: boolean; onPress: () => void }) {
  return (
    <Pressable accessibilityRole="radio" accessibilityState={{ checked: selected, disabled }} disabled={disabled} onPress={onPress} style={[styles.choice, selected && styles.choiceSelected, disabled && !selected && styles.disabled]}>
      <Text style={styles.label}>{selected ? '✓ ' : ''}{label}</Text>
      {detail ? <Text style={styles.copy}>{detail}</Text> : null}
    </Pressable>
  );
}

function Metric({ label, value }: { label: string; value: string }) {
  return <View style={styles.metric}><Text style={styles.copy}>{label}</Text><Text style={styles.metricValue}>{value}</Text></View>;
}

const styles = StyleSheet.create({
  choices: { flexDirection: 'row', flexWrap: 'wrap', gap: 10 },
  choice: { flexGrow: 1, flexBasis: 220, minHeight: 44, gap: 3, justifyContent: 'center', borderWidth: 1, borderColor: colors.border, borderRadius: 8, paddingHorizontal: 12, paddingVertical: 8 },
  choiceSelected: { borderColor: colors.accent },
  disabled: { opacity: 0.5 },
  actions: { flexDirection: 'row', flexWrap: 'wrap', alignItems: 'center', gap: 10, paddingVertical: 4 },
  metrics: { flexDirection: 'row', flexWrap: 'wrap', gap: 18 },
  metric: { gap: 2 },
  metricValue: { color: colors.text, fontSize: 16, fontWeight: '700' },
  setting: { flexDirection: 'row', alignItems: 'center', gap: 12, paddingVertical: 6 },
  settingCopy: { flex: 1, gap: 2 },
  label: { color: colors.text, fontSize: 14, fontWeight: '600' },
  copy: { color: colors.muted, fontSize: 13, lineHeight: 19 },
  warning: { color: colors.warning, fontSize: 13, lineHeight: 19 },
  error: { color: colors.danger, fontSize: 13, lineHeight: 19 },
});
