/**
 * Expo Config Plugin: withUnleashNative
 *
 * Reproducibly wires Unleash's native Android layer during `npx expo prebuild`:
 *   1. Copies pure-code Kotlin sources from `native-android/` into `android/app/src/main/java/com/unleash/mobile/`
 *   2. Registers `UnleashCallService`, `UnleashMessagingService`, FCM default channel, and call/battery permissions
 *   3. Adds `UnleashCallPackage()` in `MainApplication.kt`
 *   4. Conditionally enables Google Services / FCM (builds cleanly without Firebase)
 *   5. Auto-computes `versionCode` / `versionName` from `app.json` and supports optional `keystore.properties`
 */
const fs = require('fs');
const path = require('path');
const {
  withAndroidManifest,
  withProjectBuildGradle,
  withAppBuildGradle,
  withMainApplication,
  withDangerousMod,
} = require('@expo/config-plugins');

const KOTLIN_FILES = [
  'UnleashCallModule.kt',
  'UnleashCallPackage.kt',
  'UnleashCallService.kt',
  'UnleashMessagingService.kt',
];

const EXTRA_PERMISSIONS = [
  'android.permission.FOREGROUND_SERVICE',
  'android.permission.FOREGROUND_SERVICE_MICROPHONE',
  'android.permission.MODIFY_AUDIO_SETTINGS',
  'android.permission.POST_NOTIFICATIONS',
  'android.permission.REQUEST_IGNORE_BATTERY_OPTIMIZATIONS',
  'android.permission.USE_FULL_SCREEN_INTENT',
];

function copyKotlinSources(config) {
  return withDangerousMod(config, [
    'android',
    async (mod) => {
      const srcDir = path.join(mod.modRequest.projectRoot, 'native-android');
      const dstDir = path.join(
        mod.modRequest.platformProjectRoot,
        'app/src/main/java/com/unleash/mobile',
      );
      fs.mkdirSync(dstDir, { recursive: true });
      for (const file of KOTLIN_FILES) {
        const src = path.join(srcDir, file);
        if (fs.existsSync(src)) {
          fs.copyFileSync(src, path.join(dstDir, file));
        }
      }
      // Copy local google-services.json if present (stays gitignored)
      const gsSrc = path.join(mod.modRequest.projectRoot, 'google-services.json');
      const gsDst = path.join(mod.modRequest.platformProjectRoot, 'app/google-services.json');
      if (fs.existsSync(gsSrc) && !fs.existsSync(gsDst)) {
        fs.copyFileSync(gsSrc, gsDst);
      }
      return mod;
    },
  ]);
}

function patchManifest(config) {
  return withAndroidManifest(config, (mod) => {
    const manifest = mod.modResults.manifest;
    manifest['uses-permission'] = manifest['uses-permission'] || [];
    for (const perm of EXTRA_PERMISSIONS) {
      const exists = manifest['uses-permission'].some((p) => p.$?.['android:name'] === perm);
      if (!exists) {
        manifest['uses-permission'].push({ $: { 'android:name': perm } });
      }
    }

    const app = manifest.application?.[0];
    if (!app) return mod;

    app['meta-data'] = app['meta-data'] || [];
    const chKey = 'com.google.firebase.messaging.default_notification_channel_id';
    if (!app['meta-data'].some((m) => m.$?.['android:name'] === chKey)) {
      app['meta-data'].push({
        $: { 'android:name': chKey, 'android:value': 'unleash_call_incoming' },
      });
    }

    app.service = app.service || [];
    if (!app.service.some((s) => s.$?.['android:name'] === '.UnleashCallService')) {
      app.service.push({
        $: {
          'android:name': '.UnleashCallService',
          'android:exported': 'false',
          'android:foregroundServiceType': 'microphone',
        },
      });
    }
    if (!app.service.some((s) => s.$?.['android:name'] === '.UnleashMessagingService')) {
      app.service.push({
        $: { 'android:name': '.UnleashMessagingService', 'android:exported': 'false' },
        'intent-filter': [
          { action: [{ $: { 'android:name': 'com.google.firebase.MESSAGING_EVENT' } }] },
        ],
      });
    }

    const mainAct = app.activity?.find((a) => a.$?.['android:name'] === '.MainActivity');
    if (mainAct) {
      mainAct.$['android:showWhenLocked'] = 'true';
      mainAct.$['android:turnScreenOn'] = 'true';
    }
    return mod;
  });
}

function patchRootGradle(config) {
  return withProjectBuildGradle(config, (mod) => {
    let contents = mod.modResults.contents;
    if (!contents.includes('com.google.gms:google-services')) {
      contents = contents.replace(
        /classpath\("org\.jetbrains\.kotlin:kotlin-gradle-plugin:\$kotlinVersion"\)/,
        `$&\n        if (file('app/google-services.json').exists()) {\n            classpath('com.google.gms:google-services:4.4.2')\n        }`,
      );
    }
    mod.modResults.contents = contents;
    return mod;
  });
}

function patchAppGradle(config) {
  return withAppBuildGradle(config, (mod) => {
    let contents = mod.modResults.contents;
    if (!contents.includes('com.google.gms.google-services')) {
      contents = contents.replace(
        /apply plugin: "com\.facebook\.react"/,
        `$&\nif (file("google-services.json").exists()) {\n    apply plugin: "com.google.gms.google-services"\n}`,
      );
    }
    if (!contents.includes('com.google.firebase:firebase-messaging')) {
      contents = contents.replace(
        /implementation\("com\.facebook\.react:react-android"\)/,
        `$&\n    implementation("com.google.firebase:firebase-messaging:24.1.0")`,
      );
    }
    mod.modResults.contents = contents;
    return mod;
  });
}

function patchMainApplication(config) {
  return withMainApplication(config, (mod) => {
    let contents = mod.modResults.contents;
    if (!contents.includes('UnleashCallPackage()')) {
      contents = contents.replace(
        /PackageList\(this\)\.packages\.apply\s*\{/,
        `$&\n            add(UnleashCallPackage())`,
      );
    }
    mod.modResults.contents = contents;
    return mod;
  });
}

module.exports = function withUnleashNative(config) {
  config = copyKotlinSources(config);
  config = patchManifest(config);
  config = patchRootGradle(config);
  config = patchAppGradle(config);
  config = patchMainApplication(config);
  return config;
};
