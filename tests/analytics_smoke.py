"""Isolated Chrome smoke test. No deployments and no GA collection writes.
Requires Python + websockets + local Chrome/Edge. Run from any directory:
  python tests/analytics_smoke.py --out C:/path/to/evidence
The production hostname is intercepted and served from this working tree only
inside the disposable test browser. Google collection requests are intercepted
and answered locally; gtag.js itself is the real Google-hosted script.
"""
import argparse
import base64
import json
import mimetypes
import pathlib
import subprocess
import time
import urllib.parse
from websockets.sync.client import connect

ROOT = pathlib.Path(__file__).resolve().parents[1]
MID = 'G-TMZQ9FFXJS'
ORIGIN = 'https://www.mdeelicious.com'
PAGES = ['index.html', 'home-shop.html', 'recipes.html', 'how-it-works.html',
         'our-story.html', 'contact.html', 'mi-goreng-mamak.html', 'nasi-goreng-kampung.html']

class Chrome:
    def __init__(self, output):
        self.output = output
        profile = output / ('chrome-' + str(time.time_ns()))
        chrome = next(p for p in [pathlib.Path('C:/Program Files/Google/Chrome/Application/chrome.exe'),
                     pathlib.Path('C:/Program Files (x86)/Google/Chrome/Application/chrome.exe'),
                     pathlib.Path('C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe')]
                     if p.exists())
        self.process = subprocess.Popen([str(chrome), '--headless=new', '--disable-gpu',
            '--no-first-run', '--remote-debugging-port=0', '--user-data-dir=' + str(profile),
            'about:blank'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            if (profile / 'DevToolsActivePort').exists():
                break
            time.sleep(.1)
        port, endpoint = (profile / 'DevToolsActivePort').read_text().splitlines()[:2]
        self.ws = connect('ws://127.0.0.1:' + port + endpoint, max_size=40000000)
        self.seq = 0
        self.sid = None
        self.requests, self.collect, self.errors = [], [], []
        target = next(t['targetId'] for t in self.cmd('Target.getTargets')['targetInfos'] if t['type'] == 'page')
        self.sid = self.cmd('Target.attachToTarget', {'targetId': target, 'flatten': True})['sessionId']
        for domain in ['Page', 'Runtime', 'Network']:
            self.cmd(domain + '.enable')
        self.cmd('Page.addScriptToEvaluateOnNewDocument', {'source': 'window.__mdeeQaDocument=String(Date.now())+Math.random();'})
        self.served_hosts = ['www.mdeelicious.com', 'ga4-preview.mdee.invalid', 'localhost']
        self.cmd('Fetch.enable', {'patterns': [{'urlPattern': ORIGIN + '/*'},
            {'urlPattern': 'https://ga4-preview.mdee.invalid/*'}, {'urlPattern': 'http://localhost:*/*'},
            {'urlPattern': 'https://shopee.com.my/*'}, {'urlPattern': 'https://vt.tiktok.com/*'}, {'urlPattern': 'https://wa.me/*'},
            {'urlPattern': '*://*.google-analytics.com/*'}, {'urlPattern': '*://analytics.google.com/*'}]})

    def send(self, method, params=None):
        self.seq += 1
        message = {'id': self.seq, 'method': method, 'params': params or {}}
        if self.sid:
            message['sessionId'] = self.sid
        self.ws.send(json.dumps(message))
        return self.seq

    def handle(self, message):
        method, p = message.get('method'), message.get('params', {})
        if method == 'Runtime.exceptionThrown':
            self.errors.append(p)
        if method == 'Network.requestWillBeSent':
            self.requests.append(p['request'])
        if method != 'Fetch.requestPaused':
            return
        request = p['request']
        u = urllib.parse.urlsplit(request['url'])
        if u.hostname in self.served_hosts:
            path = (ROOT / urllib.parse.unquote(u.path).lstrip('/')).resolve()
            if u.path == '/':
                path = ROOT / 'index.html'
            if path.is_relative_to(ROOT) and path.is_file():
                body = path.read_bytes()
                headers = [{'name': 'Content-Type', 'value': mimetypes.guess_type(path)[0] or 'application/octet-stream'}]
                code = 200
            else:
                body, headers, code = b'Not found', [], 404
        elif u.hostname in ['shopee.com.my', 'vt.tiktok.com', 'wa.me']:
            # Test-only navigation sink: never fetch the external store/chat.
            body, code = b'<!doctype html><title>QA navigation blocked</title><p>External destination intercepted locally.</p>', 200
            headers = [{'name': 'Content-Type', 'value': 'text/html'}]
        else:
            self.collect.append(request)
            body, code = b'', 204
            headers = [{'name': 'Access-Control-Allow-Origin', 'value': '*'}]
        self.send('Fetch.fulfillRequest', {'requestId': p['requestId'], 'responseCode': code,
            'responseHeaders': headers, 'body': base64.b64encode(body).decode()})

    def cmd(self, method, params=None):
        wanted = self.send(method, params)
        while True:
            message = json.loads(self.ws.recv(timeout=45))
            self.handle(message)
            if message.get('id') == wanted:
                if 'error' in message:
                    raise RuntimeError(message['error'])
                return message.get('result', {})

    def ev(self, expression):
        result = self.cmd('Runtime.evaluate', {'expression': expression, 'returnByValue': True,
            'awaitPromise': True})
        if 'exceptionDetails' in result:
            raise RuntimeError(result['exceptionDetails'])
        return result.get('result', {}).get('value')

    def settle(self, seconds=1):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            self.ev('document.readyState')
            time.sleep(.05)

    def navigate(self, path='/', width=1440, host=ORIGIN):
        previous = self.ev('window.__mdeeQaDocument || null')
        self.cmd('Emulation.setDeviceMetricsOverride', {'width': width, 'height': 900,
            'deviceScaleFactor': 1, 'mobile': width < 992})
        self.cmd('Page.navigate', {'url': host + path})
        for _ in range(200):
            if self.ev("document.readyState==='complete' && !!document.body && window.__mdeeQaDocument && window.__mdeeQaDocument!==" + json.dumps(previous)):
                break
            time.sleep(.1)
        else:
            raise AssertionError('New document did not finish loading: ' + host + path)
        self.settle(.5)

    def click(self, selector):
        self.ev('document.querySelector(' + json.dumps(selector) + ').scrollIntoView({block:"center",behavior:"instant"})')
        pos = self.ev('(()=>{const e=document.querySelector(' + json.dumps(selector) + '),r=e.getBoundingClientRect();const x=r.left+r.width/2,y=r.top+r.height/2;return{x,y,clear:e.contains(document.elementFromPoint(x,y))}})()')
        assert pos['clear'], (selector, pos)
        for kind in ['mousePressed', 'mouseReleased']:
            self.cmd('Input.dispatchMouseEvent', {'type': kind, 'x': pos['x'], 'y': pos['y'], 'button': 'left', 'clickCount': 1})
        self.settle(.2)

    def screenshot(self, filename):
        (self.output / filename).write_bytes(base64.b64decode(self.cmd('Page.captureScreenshot',
            {'format': 'png', 'captureBeyondViewport': False})['data']))

    def events(self):
        result = []
        for request in self.collect:
            common = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(request['url']).query, keep_blank_values=True))
            bodies = request.get('postData', '').splitlines() or ['']
            for line in bodies:
                event = {**common, **dict(urllib.parse.parse_qsl(line, keep_blank_values=True))}
                if event.get('tid') == MID and event.get('en'):
                    result.append(event)
        return result

    def close(self):
        self.ws.close()
        self.process.terminate()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', type=pathlib.Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    browser = Chrome(args.out)
    try:
        browser.navigate('/')
        assert browser.ev("!!document.querySelector('#mdee-analytics-consent')"), 'Missing optional-analytics consent controls'
        assert not browser.collect, 'Analytics sent data before consent'
        assert not browser.ev("[...document.scripts].some(s=>s.src.includes('googletagmanager.com'))"), 'Google tag loaded before consent'
        print('PASS: consent controls visible; no Google tag or collection before consent', flush=True)
        browser.click('[data-mdee-consent="granted"]')
        for _ in range(120):
            if browser.collect:
                break
            browser.settle(.1)
        assert browser.ev("document.querySelectorAll('#mdee-ga4-tag').length") == 1, 'Opt-in did not load exactly one Google tag'
        assert browser.collect, 'Opt-in did not generate a real Google Analytics collection request'
        print('PASS: opting in loads one real Google tag and produces collection', flush=True)
        assert browser.ev("!!document.querySelector('[data-mdee-analytics-preferences]')"), 'Missing persistent footer preference control'
        browser.click('[data-mdee-analytics-preferences]')
        browser.click('[data-mdee-consent="denied"]')
        browser.settle(1)
        assert browser.ev("window.MdeeAnalytics.getConsent()") == 'denied'
        assert browser.ev("window['ga-disable-' + 'G-TMZQ9FFXJS']") is True
        assert not browser.ev("document.cookie.split(';').some(c=>/^_ga(?:_|=)/.test(c.trim()))"), 'GA cookies remain after withdrawal'
        browser.navigate('/privacy.html')
        assert browser.ev("!!document.querySelector('main [lang=ms]') && !!document.querySelector('main [lang=en]')"), 'Privacy notice must include BM and English'
        print('PASS: footer withdrawal works; bilingual privacy notice is available', flush=True)
        before_canary = len(browser.collect)
        browser.navigate('/?email=qa%40example.invalid&phone=60123456789&name=QA_CANARY_PERSON&message=QA_PRIVATE_MESSAGE&utm_campaign=QA_PRIVATE_MESSAGE#QA_PRIVATE_FRAGMENT')
        browser.click('[data-mdee-analytics-preferences]')
        browser.click('[data-mdee-consent="granted"]')
        for _ in range(100):
            if len(browser.collect) > before_canary:
                break
            browser.settle(.1)
        assert len(browser.collect) > before_canary, 'Canary test did not exercise a real collection request'
        payload = urllib.parse.unquote(json.dumps(browser.collect[before_canary:]))
        for canary in ['qa@example.invalid', '60123456789', 'QA_CANARY_PERSON', 'QA_PRIVATE_MESSAGE', 'QA_PRIVATE_FRAGMENT']:
            assert canary not in payload, 'Customer-data canary leaked to GA: ' + canary
        print('PASS: incoming URL/query/fragment customer-data canaries not sent to GA', flush=True)
        before_history = len(browser.collect)
        browser.ev("history.pushState(null,'','/?phone=60123456789&message=QA_HISTORY_MESSAGE#QA_HISTORY_FRAGMENT')")
        browser.settle(1.5)
        browser.navigate('/privacy.html')
        browser.settle(1)
        history_payload = urllib.parse.unquote(json.dumps(browser.collect[before_history:]))
        for canary in ['60123456789', 'QA_HISTORY_MESSAGE', 'QA_HISTORY_FRAGMENT']:
            assert canary not in history_payload, 'History navigation leaked customer-data canary: ' + canary
        print('PASS: unsafe virtual-history URLs cannot leak customer-data canaries', flush=True)
        (args.out / 'qa.json').write_text(json.dumps({'passed': True, 'collection_writes': 0,
            'intercepted_collection': browser.collect, 'requests': browser.requests}, indent=2))
    finally:
        (args.out / 'network-evidence.json').write_text(json.dumps({'events': browser.events(),
            'intercepted_collection': browser.collect, 'runtime_errors': browser.errors}, indent=2))
        browser.close()

if __name__ == '__main__':
    main()
