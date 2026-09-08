from urllib.parse import urlparse
import time
import json
from pathlib import Path
from playwright.sync_api import sync_playwright

class WebCrawler:
    def __init__(self, out_dir, max_depth = 2, links_per_page = 5, timeout=30):
        self.out_dir = Path(out_dir)
        self.max_depth = max_depth
        self.links_per_page = links_per_page
        self.timeout = timeout

        self.visited = set()
        self.manifest = {}

        self.out_dir.mkdir(parents=True, exist_ok=True)


        self.playwright = None
        self.browser = None
        self.page = None



    def _normalize_url(self, url):
        parsed = urlparse(url)
        parsed = parsed._replace(fragment="")
        return parsed.geturl()
    

    ## Main for starting bfs
    def crawl(self, start_url):
        self.playwright = sync_playwright().start()
        self.browser = self.playwright.chromium.launch(
            headless=True
        )
        self.page = self.browser.new_page()

        # Start to crawl curr


    def _crawl_page(self, url, depth, parent_url, relevance):
        if(depth >self.max_depth):
            return



    
        
