// يرسم كروت الأخبار بصفحة الاستوديو نفسها (index.html بجذر المستودع)
// الاستخدام: node render.js jobs.json   ← مصفوفة [{tpl,title,loc,cat,image,out}]
const {chromium} = require('playwright');
const fs = require('fs');
const path = require('path');

const STUDIO = 'file://' + path.resolve(__dirname, process.env.STUDIO_HTML || '../index.html');
const clean = s => String(s || '').replace(/[\[\]]/g, '').trim();

(async () => {
  const jobs = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
  const browser = await chromium.launch();
  for (const job of jobs) {
    const page = await browser.newPage({viewport: {width: 1500, height: 1100}});
    const state = {
      tpl: job.tpl || 'split-d', size: job.size || 'post45',
      title: clean(job.title), loc: clean(job.loc) || 'الأنبار', cat: clean(job.cat) || 'محلي',
      ent: clean(job.ent), autoT: true, showDate: true, showTime: true, showStrip: true,
      fontV: 2, weight: job.weight || 700,
    };
    try {
      await page.addInitScript(s => {
        try { localStorage.clear(); localStorage.setItem('anbarStudio.v1', JSON.stringify(s)); } catch (e) {}
      }, state);
      await page.goto(STUDIO);
      await page.evaluate(() => document.fonts.ready);
      await page.waitForTimeout(300);
      const img = job.image && fs.existsSync(job.image) ? job.image : path.join(__dirname, 'assets', 'fallback.jpg');
      await page.setInputFiles('#fileIn', img);
      await page.waitForTimeout(1200);
      const data = await page.evaluate(() => {
        const cv = document.getElementById('cv');
        render(cv.getContext('2d'), performance.now(), {still: true});
        return cv.toDataURL('image/jpeg', 0.92);
      });
      fs.writeFileSync(job.out, Buffer.from(data.split(',')[1], 'base64'));
      console.log('ok', job.out);
    } catch (e) {
      console.error('fail', job.out, e.message);
    }
    await page.close();
  }
  await browser.close();
})().catch(e => { console.error(e); process.exit(1); });
