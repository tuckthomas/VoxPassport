import { Linking, StyleSheet, Text, View } from 'react-native';
import type { VoiceConversionProvider } from '@/api/contracts';
import { RaisedButton } from '@/components/RaisedButton';
import { StatusLight } from '@/components/StatusLight';
import { WidgetCard } from '@/components/WidgetCard';
import { colors } from '@/theme';
import type { VoiceConversionState } from './useVoiceConversion';

/** The conversion models, described only by what the runtime reports about them. */
export function VoiceConversionModels({ conversion }: { conversion: VoiceConversionState }) {
  const { status, profiles, profileId, busy, error, run } = conversion;
  if (!status) return <Text style={error ? styles.error : styles.copy}>{error || 'Loading voice conversion models…'}</Text>;
  const downloading = status.providers.some((provider) => provider.install?.phase === 'downloading');
  return (
    <View style={styles.list}>
      {!profiles.length ? <Text style={styles.copy}>Create a voice profile first. A conversion model needs a saved voice to match.</Text> : null}
      <View style={styles.grid}>
        {status.providers.map((provider) => {
          const selected = status.selection.provider_id === provider.provider_id;
          const inUse = selected && status.selection.profile_id === profileId;
          const activating = busy === `activate:${provider.provider_id}`;
          return (
            <WidgetCard key={provider.provider_id} active={selected} style={styles.card}>
              <View style={styles.row}>
                <StatusLight tone={selected ? (status.loaded ? 'green' : 'white') : 'off'} size={9} />
                <Text style={styles.name}>{provider.display_name}</Text>
                {selected ? <Text style={styles.state}>{status.loaded ? 'Loaded' : 'Selected'}</Text> : null}
              </View>
              <Text style={styles.copy}>{provider.description}</Text>
              <Text style={styles.copy}>{facts(provider).join(' · ')}</Text>
              <Text accessibilityRole="link" style={styles.link} onPress={() => void Linking.openURL(provider.license.url)}>
                License: {provider.license.name}
              </Text>
              {provider.install?.phase === 'downloading' ? <Text style={styles.copy}>Downloading… {provider.install.percent.toFixed(0)}%</Text> : null}
              {provider.install?.phase === 'failed' ? <Text style={styles.error}>{provider.install.error}</Text> : null}
              {provider.installed ? (
                <RaisedButton
                  compact
                  indicator
                  latched={inUse}
                  label={activating ? 'LOADING…' : inUse ? 'IN USE' : selected ? 'USE THIS VOICE' : 'USE'}
                  disabled={Boolean(busy) || inUse || !profileId || status.live.active}
                  onPress={() => void run(`activate:${provider.provider_id}`, (api) => api.activateVoiceConversion(provider.provider_id, profileId!))}
                />
              ) : (
                <RaisedButton
                  compact
                  label={provider.installable ? `DOWNLOAD ${size(provider.download_bytes)}` : 'NOT AVAILABLE ON THIS SYSTEM'}
                  disabled={Boolean(busy) || downloading || !provider.installable}
                  onPress={() => void run('install', (api) => api.installVoiceConversion(provider.provider_id))}
                />
              )}
            </WidgetCard>
          );
        })}
      </View>
      {error ? <Text accessibilityRole="alert" style={styles.error}>{error}</Text> : null}
    </View>
  );
}

function facts(provider: VoiceConversionProvider): string[] {
  const evidence = { supported: 'Works across languages', unsupported: 'Same language only', unverified: 'Not yet tested across languages' };
  return [
    provider.features.true_streaming ? 'Streams by itself' : 'Runs on a moving window',
    provider.features.devices.includes('cpu') ? 'Graphics card or processor' : 'Needs a graphics card',
    evidence[provider.features.cross_lingual],
    provider.features.personalized_adaptation ? 'Can be trained on a voice' : 'No training needed',
  ];
}

function size(bytes: number | null): string {
  if (!bytes) return '';
  return bytes >= 1e9 ? `(${(bytes / 1e9).toFixed(1)} GB)` : `(${Math.round(bytes / 1e6)} MB)`;
}

const styles = StyleSheet.create({
  list: { gap: 12 },
  grid: { flexDirection: 'row', flexWrap: 'wrap', gap: 14 },
  card: { flexGrow: 1, flexBasis: 300, maxWidth: 520 },
  row: { flexDirection: 'row', alignItems: 'center', gap: 8 },
  name: { flex: 1, color: colors.text, fontSize: 15, fontWeight: '700' },
  state: { color: colors.success, fontSize: 13, fontWeight: '700' },
  copy: { color: colors.muted, fontSize: 13, lineHeight: 19 },
  link: { color: colors.accent, fontSize: 13 },
  error: { color: colors.danger, fontSize: 13, lineHeight: 19 },
});
