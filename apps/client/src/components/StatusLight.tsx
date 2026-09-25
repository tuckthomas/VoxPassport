import { StyleSheet, View } from 'react-native';

export type StatusLightTone = 'green' | 'white' | 'red' | 'off';

const tones = {
  green: { core: '#d1ffe7', edge: '#6effb0', shadow: 'rgba(52,255,145,.9)' },
  white: { core: '#ffffff', edge: '#e2eeff', shadow: 'rgba(225,238,255,.8)' },
  red: { core: '#f87171', edge: '#7f1d1d', shadow: 'rgba(248,113,113,.42)' },
  off: { core: '#26303a', edge: '#111827', shadow: 'transparent' },
} as const;

export function StatusLight({ tone = 'green', size = 8 }: { tone?: StatusLightTone; size?: number }) {
  const colors = tones[tone];
  const lit = tone !== 'off';
  const white = tone === 'white';
  const green = tone === 'green';
  const coreSize = size * (white ? 1 : green ? 0.8 : 0.58);
  return <View pointerEvents="none" style={[styles.root, { width: size, height: size }]}>
    <View style={[styles.bezel, { width: size, height: size, borderRadius: size / 2 }, white && {
      borderWidth: 0,
      backgroundColor: '#ffffff',
      boxShadow: `0 0 ${size * 0.7}px 2px rgba(255,255,255,1), 0 0 ${size * 1.8}px 4px rgba(225,240,255,.85), 0 0 ${size * 3.5}px 7px rgba(190,220,255,.45)`,
    }, green && {
      borderWidth: 0,
      backgroundColor: '#34ee87',
      boxShadow: `0 0 ${size * 0.6}px 1px rgba(110,255,176,.95), 0 0 ${size * 1.5}px 3px rgba(34,240,120,.7), 0 0 ${size * 2.6}px 5px rgba(20,220,100,.3)`,
    }]}>
      <View style={[styles.core, {
        width: coreSize,
        height: coreSize,
        borderRadius: coreSize / 2,
        backgroundColor: colors.core,
        borderColor: colors.edge,
        ...(white || green ? { borderWidth: 0 } : {}),
        boxShadow: white
          ? `0 0 2px 1px rgba(255,255,255,.95), 0 0 ${size * 0.8}px ${colors.shadow}`
          : green ? `0 0 2px 1px rgba(200,255,225,.95), 0 0 ${size}px ${colors.shadow}`
          : lit ? `inset 0 0 1px rgba(255,255,255,.32), 0 0 ${Math.max(3, Math.round(size * 0.55))}px ${colors.shadow}` : 'inset 0 1px 2px rgba(0,0,0,.9)',
      }]} />
    </View>
  </View>;
}

const styles = StyleSheet.create({
  root: { position: 'relative', alignItems: 'center', justifyContent: 'center' },
  bezel: { alignItems: 'center', justifyContent: 'center', backgroundColor: '#05070a', borderWidth: 1, borderColor: '#202833', boxShadow: 'inset 0 1px 2px rgba(0,0,0,.95)' },
  core: { borderWidth: 0.5 },
});
