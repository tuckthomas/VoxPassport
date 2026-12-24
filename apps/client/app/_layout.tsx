import { Stack } from 'expo-router';
import { StatusBar } from 'expo-status-bar';
import { StudioShell } from '@/components/StudioShell';
import { AuthProvider } from '@/auth/AuthContext';
import { RuntimeTargetProvider } from '@/config/RuntimeTargetContext';

export default function RootLayout() {
  return (
    <RuntimeTargetProvider>
      <AuthProvider>
        <StatusBar style="light" />
        <StudioShell>
        <Stack
          screenOptions={{
            headerShown: false,
            animation: 'none',
            headerStyle: { backgroundColor: '#0b1020' },
            headerTintColor: '#f8fafc',
            contentStyle: { backgroundColor: '#090d16' },
          }}
        >
          <Stack.Screen name="index" options={{ title: 'VoxPassport' }} />
          <Stack.Screen name="translator" options={{ title: 'Translator' }} />
          <Stack.Screen name="models" options={{ title: 'Models & Engines' }} />
          <Stack.Screen name="voice-profiles" options={{ title: 'Voice Profiles' }} />
          <Stack.Screen name="voice-conversion" options={{ title: 'Voice Conversion' }} />
          <Stack.Screen name="runtime" options={{ title: 'Runtime & Audio' }} />
          <Stack.Screen name="settings" options={{ title: 'Settings' }} />
          <Stack.Screen name="account" options={{ title: 'Account' }} />
          <Stack.Screen name="login" options={{ title: 'Sign in' }} />
          <Stack.Screen name="signup" options={{ title: 'Create account' }} />
          <Stack.Screen name="forgot-password" options={{ title: 'Reset password' }} />
          <Stack.Screen name="reset-password" options={{ title: 'Choose new password' }} />
          <Stack.Screen name="verify-email" options={{ title: 'Verify email' }} />
        </Stack>
        </StudioShell>
      </AuthProvider>
    </RuntimeTargetProvider>
  );
}
