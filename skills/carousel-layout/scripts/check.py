"""Check trusted local HTML and optionally export its sections."""
import argparse
from pathlib import Path
from playwright.sync_api import sync_playwright

parser = argparse.ArgumentParser()
parser.add_argument('--chromium')
parser.add_argument('html', type=Path)
mode = parser.add_mutually_exclusive_group()
mode.add_argument('--export', type=Path)
mode.add_argument('--structure', action='store_true')
args = parser.parse_args()
with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path=args.chromium)
    page = browser.new_page(viewport={'width':1080,'height':1350}, device_scale_factor=1)
    page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(('file:', 'data:')) else route.abort())
    page.goto(args.html.resolve(strict=True).as_uri())
    issues = page.evaluate("""async structure => {
      await document.fonts.ready;
      const errors = [];
      for(const name of ['Head','Accent','Mono']){
        const font = [...document.fonts].find(f=>f.family===name);
        if(!font || font.status!=='loaded') errors.push('Шрифт '+name);
      }
      if(!document.querySelector('section')) errors.push('Нет страниц');
      document.querySelectorAll('section').forEach((s,i)=>{
        const error=x=>errors.push((i+1)+' / '+x);
        if(s.offsetWidth!==1080 || s.offsetHeight!==1350) error('Размер');
        for(const e of [s,...s.querySelectorAll('header,h1,main,aside,article,footer')]){
          if(e.scrollWidth>e.clientWidth+1 || e.scrollHeight>e.clientHeight+1)
             error('Переполнение '+e.tagName);
        }
        for(const img of s.querySelectorAll('img')){
          if(structure && !img.hasAttribute('src')) continue;
          if(!img.naturalWidth || !img.alt.trim()) error('Иллюстрация или alt');
        }
      });
      return errors;
    }""",args.structure)
    if issues:
        raise SystemExit('\n'.join(issues))
    slides = page.locator('section')
    print('Проверено страниц:',slides.count())
    if args.export:
        args.export.mkdir(parents=True,exist_ok=False)
        for i in range(slides.count()):
            slides.nth(i).screenshot(path=args.export/f'{i+1:02}.png')
    browser.close()
