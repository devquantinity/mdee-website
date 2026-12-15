"""Full GA4 QA with real gtag.js, local responses and blocked collection.
Run: python tests/analytics_full.py --out C:/path/to/evidence
Never performs checkout or sends WhatsApp/email messages.
"""
import argparse
import json
import pathlib
import time
from analytics_smoke import Chrome, MID, ORIGIN, PAGES

KEY = 'mdee.analytics.consent.v1'

def wait_for(b, predicate, message, seconds=15):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if predicate():
            return
        b.settle(.1)
    raise AssertionError(message)

def count(b, name):
    return sum(e.get('en') == name for e in b.events())

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', type=pathlib.Path, required=True)
    parser.add_argument('--links-only', action='store_true')
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    b = Chrome(args.out)
    results = {'passed': False, 'collection_writes': 0, 'views': [], 'outbound_clicks': [], 'screenshots': []}
    try:
        # Every page/viewport: visible non-blocking consent, reject, then one page view.
        for width in ([] if args.links_only else [1440, 768, 390, 360]):
            for page in PAGES + ['privacy.html']:
                b.navigate('/' + page, width)
                b.ev('localStorage.removeItem(' + json.dumps(KEY) + ')')
                b.navigate('/' + page, width)
                assert not b.ev("document.querySelector('#mdee-analytics-consent').hidden")
                assert b.ev("document.querySelectorAll('#mdee-ga4-tag').length") == 0
                prior = len(b.collect)
                b.settle(.3)
                assert len(b.collect) == prior, 'Pre-consent collection on ' + page
                geometry = b.ev("(()=>{let p=document.querySelector('#mdee-analytics-consent');return{inner:innerWidth,client:document.documentElement.clientWidth,scroll:document.documentElement.scrollWidth,buttons:[...p.querySelectorAll('button')].map(e=>{let r=e.getBoundingClientRect();return{left:r.left,right:r.right,top:r.top,height:r.height,width:r.width}})}})()")
                assert geometry['inner'] == width, (width, geometry)
                assert geometry['scroll'] <= geometry['client'], (page, width, geometry)
                assert all(r['left'] >= 0 and r['right'] <= width and r['height'] >= 44 for r in geometry['buttons'])
                b.ev("document.querySelector('#mdee-analytics-consent').scrollIntoView({block:'start',behavior:'instant'})")
                b.screenshot(page.replace('.html', '') + '-consent-' + str(width) + '.png')
                b.click('[data-mdee-consent="denied"]')
                b.settle(.3)
                assert len(b.collect) == prior, 'Reject caused collection'
                b.navigate('/' + page, width)
                assert b.ev("document.querySelector('#mdee-analytics-consent').hidden")
                assert not b.ev("document.querySelector('#mdee-ga4-tag')")
                b.click('[data-mdee-analytics-preferences]')
                pv = count(b, 'page_view')
                b.click('[data-mdee-consent="granted"]')
                wait_for(b, lambda: count(b, 'page_view') > pv, 'Missing page view on ' + page)
                b.settle(.5)
                assert count(b, 'page_view') == pv + 1, 'Duplicate page_view on ' + page
                assert b.ev("document.querySelectorAll('#mdee-ga4-tag').length") == 1
                assert b.ev("dataLayer.filter(x=>x[0]==='config'&&x[1]==='G-TMZQ9FFXJS').length") == 1
                cookies = [c for c in b.cmd('Network.getAllCookies')['cookies'] if c['name'].startswith('_ga')]
                assert cookies and all(c['expires'] <= time.time() + 90*24*60*60 + 120 for c in cookies), ('Cookie lifetime exceeds stated 90 days', cookies)
                results['views'].append({'page': page, 'width': width, 'one_page_view': True, 'consent': True, 'geometry': geometry})
                print('PASS page', page, width, flush=True)
        # Representative real-pointer outbound clicks; external HTML is intercepted.
        b.navigate('/home-shop.html', 1440)
        if b.ev("window.MdeeAnalytics.getConsent()") != 'granted':
            b.click('[data-mdee-consent="granted"]')
        wait_for(b, lambda: b.ev("typeof window.gtag==='function'"), 'Tag did not start')
        b.settle(1)
        # Do not preventDefault: Enhanced Measurement validates link activations.
        # Target this test tab only, where Fetch supplies a local navigation sink.
        for platform, selector, domain in [
            ('Shopee', '.buy-row a.buy-shopee', 'shopee.com.my'),
            ('TikTok Shop', '.buy-row a.buy-tiktok', 'vt.tiktok.com'),
            ('WhatsApp', '.mdee-site-footer-phone', 'wa.me')]:
            b.navigate('/home-shop.html', 1440)
            wait_for(b, lambda: b.ev("!!window.google_tag_manager"), 'Google tag not ready')
            b.settle(1)
            old = [e for e in b.events() if e.get('en') == 'click']
            b.ev('document.querySelector(' + json.dumps(selector) + ').target="_self"')
            b.click(selector)
            b.settle(.3)
            b.navigate('/recipes.html')
            wait_for(b, lambda: len([e for e in b.events() if e.get('en') == 'click']) > len(old), 'Missing Enhanced Measurement click: ' + platform)
            b.settle(.5)
            clicks = [e for e in b.events() if e.get('en') == 'click'][len(old):]
            assert len(clicks) == 1, ('Duplicate outbound click', platform, clicks)
            assert clicks[0].get('ep.link_domain') == domain, clicks
            results['outbound_clicks'].append({'platform': platform, 'count': 1, 'link_domain': domain})
        # Duplicate inclusion cannot create a second tag/config/page view.
        pv = count(b, 'page_view')
        b.ev("(()=>{const s=document.createElement('script');s.src='/asset/mdee-analytics.js';document.head.append(s)})()")
        b.settle(1)
        assert b.ev("document.querySelectorAll('#mdee-ga4-tag').length") == 1
        assert count(b, 'page_view') == pv
        results['duplicate_inclusion_guard'] = True
        # Withdrawal and expiry stop future events, including scroll/click.
        b.click('[data-mdee-analytics-preferences]')
        b.click('[data-mdee-consent="denied"]')
        prior = len(b.collect)
        b.ev("window.scrollTo({top:document.body.scrollHeight,behavior:'instant'})")
        b.settle(2)
        assert len(b.collect) == prior, 'Collection continued after withdrawal'
        remaining = [c for c in b.cmd('Network.getAllCookies')['cookies'] if c['name'].startswith('_ga') and c['domain'].lstrip('.') == 'mdeelicious.com']
        assert not remaining, ('Cookies after withdrawal', remaining, b.ev("({disabled:window['ga-disable-G-TMZQ9FFXJS'],cookie:document.cookie,choice:window.MdeeAnalytics.getConsent()})"))
        results['withdrawal_no_collection'] = True
        b.ev('localStorage.setItem(' + json.dumps(KEY) + ',JSON.stringify({version:1,choice:"granted",expires:Date.now()-1}))')
        b.navigate('/recipes.html')
        assert not b.ev("document.querySelector('#mdee-analytics-consent').hidden")
        assert not b.ev("document.querySelector('#mdee-ga4-tag')")
        results['expired_consent_denied'] = True
        # Preview and localhost remain silent even after a real opt-in.
        for host in ['https://ga4-preview.mdee.invalid', 'http://localhost:54636']:
            b.navigate('/index.html', host=host)
            prior = len(b.collect)
            b.click('[data-mdee-consent="granted"]')
            b.settle(1)
            assert not b.ev("document.querySelector('#mdee-ga4-tag')")
            assert len(b.collect) == prior, ('Non-production origin tracked', host)
        results['preview_local_disabled'] = True
        assert not b.errors, b.errors
        results['passed'] = True
        print('ALL FULL QA PASS', len(results['views']), 'page/viewports', flush=True)
    finally:
        results['events'] = b.events()
        results['intercepted_collection'] = b.collect
        results['runtime_errors'] = b.errors
        results['screenshots'] = sorted(p.name for p in args.out.glob('*.png'))
        (args.out / 'qa.json').write_text(json.dumps(results, indent=2), encoding='utf-8')
        b.close()

if __name__ == '__main__':
    main()
