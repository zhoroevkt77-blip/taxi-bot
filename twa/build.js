// v258/v259: Android долбоорун сайттын manifest.json'унан түзөт (Bubblewrap).
// GitHub Actions'та гана иштейт — .github/workflows/android.yml караңыз.
const fs = require('fs');
const path = require('path');
const { TwaManifest, TwaGenerator, ConsoleLog } = require('@bubblewrap/core');

const SITE = 'https://taxi-tap-region.up.railway.app';
const LOC_DEP = 'com.google.androidbrowserhelper:locationdelegation:1.1.1';
const LOC_PKG = 'com.google.androidbrowserhelper.locationdelegation';

function walk(dir, name, out) {
  for (const f of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, f.name);
    if (f.isDirectory()) walk(p, name, out);
    else if (f.name === name) out.push(p);
  }
  return out;
}

// v259: GPS (location delegation) сөзсүз кошулсун — Bubblewrap кошпой
// калса да, өзүбүз кошобуз.
function ensureLocation(root) {
  const gradle = path.join(root, 'app', 'build.gradle');
  let g = fs.readFileSync(gradle, 'utf8');
  if (!g.includes('locationdelegation')) {
    g = g.replace(/dependencies\s*\{/, (m) => m + `\n    implementation '${LOC_DEP}'`);
    fs.writeFileSync(gradle, g);
    console.log('[v259] build.gradle: locationdelegation кошулду');
  }

  const man = path.join(root, 'app', 'src', 'main', 'AndroidManifest.xml');
  let x = fs.readFileSync(man, 'utf8');
  const perms = ['ACCESS_FINE_LOCATION', 'ACCESS_COARSE_LOCATION'];
  for (const p of perms) {
    if (!x.includes('android.permission.' + p)) {
      x = x.replace(/<application/, `<uses-permission android:name="android.permission.${p}" />\n    <application`);
      console.log('[v259] AndroidManifest: ' + p + ' кошулду');
    }
  }
  if (!x.includes(LOC_PKG + '.PermissionRequestActivity')) {
    x = x.replace(/<\/application>/,
      `    <activity android:name="${LOC_PKG}.PermissionRequestActivity"\n` +
      `            android:theme="@android:style/Theme.Translucent.NoTitleBar"\n` +
      `            android:exported="false" />\n    </application>`);
    console.log('[v259] AndroidManifest: PermissionRequestActivity кошулду');
  }
  fs.writeFileSync(man, x);

  const ds = walk(path.join(root, 'app', 'src', 'main', 'java'), 'DelegationService.java', []);
  for (const f of ds) {
    let j = fs.readFileSync(f, 'utf8');
    if (j.includes('LocationDelegationExtraCommandHandler')) continue;
    const reg = `registerExtraCommandHandler(new ${LOC_PKG}.LocationDelegationExtraCommandHandler());`;
    if (/super\.onCreate\(\);/.test(j)) {
      j = j.replace(/super\.onCreate\(\);/, `super.onCreate();\n        ${reg}`);
    } else {
      const i = j.lastIndexOf('}');
      j = j.slice(0, i) +
        `    @Override\n    public void onCreate() {\n        super.onCreate();\n        ${reg}\n    }\n` +
        j.slice(i);
    }
    fs.writeFileSync(f, j);
    console.log('[v259] DelegationService: LocationDelegation катталды → ' + f);
  }
}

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
  ensureLocation(out);

  // Текшерүү үчүн логго чыгарабыз
  console.log('----- twa-manifest features -----');
  console.log(JSON.stringify(m.features));
  console.log('----- build.gradle dependencies -----');
  console.log((fs.readFileSync(path.join(out, 'app', 'build.gradle'), 'utf8')
    .match(/dependencies\s*\{[\s\S]*?\n\}/) || [''])[0]);
  console.log('----- AndroidManifest permissions -----');
  console.log(fs.readFileSync(path.join(out, 'app', 'src', 'main', 'AndroidManifest.xml'), 'utf8')
    .split('\n').filter((l) => /permission|locationdelegation/i.test(l)).join('\n'));
  console.log('Долбоор даяр:', out);
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
