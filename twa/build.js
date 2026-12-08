// v258: Android долбоорун сайттын manifest.json'унан түзөт (Bubblewrap).
// GitHub Actions'та гана иштейт — .github/workflows/android.yml караңыз.
const path = require('path');
const { TwaManifest, TwaGenerator, ConsoleLog } = require('@bubblewrap/core');

const SITE = 'https://taxi-tap-region.up.railway.app';

(async () => {
  const log = new ConsoleLog('twa');
  const m = await TwaManifest.fromWebManifest(SITE + '/manifest.json');

  m.packageId = 'kg.taxitap.region';
  m.host = 'taxi-tap-region.up.railway.app';
  m.name = 'Такси ТАП! Регион';
  m.launcherName = 'ТАП! Регион';
  m.appVersionCode = parseInt(process.env.VCODE || '1', 10);
  m.appVersionName = process.env.VNAME || '1.0.0';
  m.signingKey = { path: path.resolve(__dirname, 'upload.jks'), alias: 'upload' };
  m.enableNotifications = true;
  m.features = Object.assign({}, m.features || {}, {
    locationDelegation: { enabled: true },
  });
  m.fallbackType = 'customtabs';
  m.enableSiteSettingsShortcut = true;
  m.generatorApp = 'taxi-tap-ci';

  if (typeof m.validate === 'function') {
    const err = m.validate();
    if (err) throw new Error('twa-manifest: ' + err);
  }

  const out = path.resolve(__dirname, 'app-src');
  await m.saveToFile(path.join(__dirname, 'twa-manifest.json'));
  await new TwaGenerator().createTwaProject(out, m, log);
  console.log('Долбоор даяр:', out);
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
