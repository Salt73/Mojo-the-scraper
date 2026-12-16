import io
import json
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import requests
import streamlit as st
from apscheduler.schedulers.background import BackgroundScheduler
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# JavaScript renderers: Playwright (preferred) & Selenium (fallback)
try:
    from playwright.sync_api import sync_playwright  # noqa: F401
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False

try:
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait
    SELENIUM_AVAILABLE = True
except ImportError:
    SELENIUM_AVAILABLE = False


LOOT_DIR = Path(__file__).resolve().parent / "mojo_loot"


def _fetch_with_playwright_subprocess(url: str, user_agent: str, timeout_ms: int = 25000) -> Tuple[Optional[str], Optional[str]]:
    """Run Playwright in an isolated subprocess to avoid asyncio event-loop clashes on Windows/Streamlit."""
    runner = (
        "import json, sys\n"
        "from playwright.sync_api import sync_playwright\n"
        "cfg = json.loads(sys.argv[1])\n"
        "with sync_playwright() as p:\n"
        "    browser = p.chromium.launch(headless=True)\n"
        "    context = browser.new_context(user_agent=cfg['ua'])\n"
        "    page = context.new_page()\n"
        "    page.goto(cfg['url'], wait_until='domcontentloaded', timeout=cfg['timeout'])\n"
        "    try:\n"
        "        page.wait_for_load_state('networkidle', timeout=5000)\n"
        "    except Exception:\n"
        "        pass\n"
        "    html = page.content()\n"
        "    browser.close()\n"
        "sys.stdout.buffer.write(html.encode('utf-8'))\n"
    )
    payload = json.dumps({"url": url, "ua": user_agent, "timeout": timeout_ms})

    def _run() -> Tuple[Optional[str], Optional[str]]:
        proc = subprocess.run(
            [sys.executable, "-c", runner, payload],
            capture_output=True,
            timeout=(timeout_ms / 1000) + 15,
        )
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout.decode("utf-8", errors="replace"), None
        err = proc.stderr.decode("utf-8", errors="replace").strip() or f"Exit code {proc.returncode}"
        return None, err

    try:
        html, err = _run()
        # First run on a fresh machine: the Chromium browser binary is not downloaded yet.
        if err and ("Executable doesn't exist" in err or "playwright install" in err):
            try:
                subprocess.run(
                    [sys.executable, "-m", "playwright", "install", "chromium"],
                    capture_output=True,
                    timeout=600,
                )
                html, err = _run()
            except Exception as exc:
                return None, f"Automatic 'playwright install chromium' failed: {exc}"
        if err and len(err) > 300:
            err = err[-300:]  # keep only the useful tail of long Playwright errors
        return html, err
    except Exception as exc:
        return None, str(exc)


class AdvancedWebScraper:
    """
    Advanced web scraper with multiple extraction methods,
    JavaScript handling (Playwright + Selenium fallback), polite robots.txt checks,
    retries, and data processing capabilities.
    """

    def __init__(
        self,
        url: str,
        use_js: bool = False,
        js_engine: str = "auto",
        respect_robots: bool = True,
        retries: int = 3,
        notify_ui: bool = True,
    ):
        self.url = self._normalize_url(url)
        self.use_js = use_js
        self.js_engine = js_engine  # "auto", "playwright", or "selenium"
        self.respect_robots = respect_robots
        self.notify_ui = notify_ui
        self.last_error: Optional[str] = None
        self.renderer_used: Optional[str] = None

        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
        }

        self.session = requests.Session()
        retry_strategy = Retry(
            total=retries,
            backoff_factor=0.8,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=("HEAD", "GET", "OPTIONS"),
        )
        adapter = HTTPAdapter(max_retries=retry_strategy)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

        self.soup: Optional[BeautifulSoup] = None
        self.html: Optional[str] = None

    @staticmethod
    def _normalize_url(url: str) -> str:
        url = (url or "").strip()
        if url and not urlparse(url).scheme:
            url = "https://" + url
        return url

    def _warn(self, message: str) -> None:
        if self.notify_ui:
            st.warning(message)

    def _error(self, message: str) -> None:
        self.last_error = message
        if self.notify_ui:
            st.error(message)

    def is_allowed_by_robots(self) -> Tuple[bool, Optional[float]]:
        """Check robots.txt for permission and optional crawl-delay."""
        parsed = urlparse(self.url)
        if not parsed.scheme or not parsed.netloc:
            return True, None
        robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        try:
            resp = self.session.get(robots_url, headers=self.headers, timeout=6)
            if resp.status_code >= 400:
                return True, None  # No valid robots.txt means allowed
            rp = RobotFileParser()
            rp.parse(resp.text.splitlines())
            allowed = rp.can_fetch(self.headers["User-Agent"], self.url) and rp.can_fetch("*", self.url)
            crawl_delay = rp.crawl_delay("*")
            return allowed, float(crawl_delay) if crawl_delay else None
        except Exception:
            # Unreachable robots.txt should not crash scraping
            return True, None

    def fetch_page_requests(self) -> Optional[str]:
        """Fetch page using requests (for static content) with automatic retries."""
        try:
            response = self.session.get(
                self.url,
                headers=self.headers,
                timeout=15,
                allow_redirects=True,
            )
            response.raise_for_status()
            self.renderer_used = "requests"
            return response.text
        except requests.exceptions.RequestException as exc:
            self._error(f"❌ Error fetching page: {exc}")
            return None

    def fetch_page_playwright(self) -> Optional[str]:
        """Fetch page using Playwright Chromium (preferred for JavaScript pages)."""
        if not PLAYWRIGHT_AVAILABLE:
            return None
        html, err = _fetch_with_playwright_subprocess(self.url, self.headers["User-Agent"])
        if html:
            self.renderer_used = "Playwright (Chromium)"
            return html
        self._warn(f"⚠️ Playwright could not render page ({err}).")
        return None

    def fetch_page_selenium(self) -> Optional[str]:
        """Fetch page using Selenium (fallback for JavaScript-rendered content)."""
        if not SELENIUM_AVAILABLE:
            self._warn("⚠️ Selenium not available. Install selenium and chromedriver.")
            return None

        driver = None
        try:
            options = Options()
            options.add_argument("--headless=new")
            options.add_argument("--no-sandbox")
            options.add_argument("--disable-dev-shm-usage")
            options.add_argument("--disable-gpu")
            options.add_argument(f"user-agent={self.headers['User-Agent']}")

            driver = webdriver.Chrome(options=options)
            driver.get(self.url)

            WebDriverWait(driver, 10).until(
                EC.presence_of_element_located((By.TAG_NAME, "body"))
            )
            time.sleep(2)
            html = driver.page_source
            self.renderer_used = "Selenium (Chrome)"
            return html
        except Exception as exc:
            self._error(f"❌ Selenium error: {exc}")
            return None
        finally:
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    pass

    def fetch_page_js(self) -> Optional[str]:
        """Render dynamic page with Playwright first, falling back to Selenium."""
        engine = (self.js_engine or "auto").lower()

        if engine == "playwright":
            if not PLAYWRIGHT_AVAILABLE:
                self._error("❌ Playwright is not installed. Run `pip install playwright && playwright install chromium`.")
                return None
            html = self.fetch_page_playwright()
            if html is None:
                self._error("❌ Playwright failed to render the page.")
            return html

        if engine == "selenium":
            return self.fetch_page_selenium()

        # Auto mode: Playwright -> Selenium -> static requests fallback
        if PLAYWRIGHT_AVAILABLE:
            html = self.fetch_page_playwright()
            if html:
                return html
            if SELENIUM_AVAILABLE:
                self._warn("🔄 Falling back to Selenium...")
                return self.fetch_page_selenium()
            self._error("❌ Playwright failed and Selenium is not installed.")
            return None

        if SELENIUM_AVAILABLE:
            return self.fetch_page_selenium()

        self._warn("⚠️ Neither Playwright nor Selenium is installed — falling back to static HTTP requests.")
        return self.fetch_page_requests()

    def fetch_page(self) -> bool:
        """Main fetch method — checks robots.txt (unless overridden) and fetches HTML."""
        if self.respect_robots:
            allowed, crawl_delay = self.is_allowed_by_robots()
            if not allowed:
                self._error(
                    "🤖 Blocked by `robots.txt`! Even Mojo respects polite boundaries "
                    "(toggle 'Evil Override: Ignore robots.txt' in the sidebar if you have permission)."
                )
                return False
            if crawl_delay and crawl_delay > 0:
                time.sleep(min(crawl_delay, 10.0))

        if self.use_js:
            self.html = self.fetch_page_js()
        else:
            self.html = self.fetch_page_requests()

        if self.html:
            self.soup = BeautifulSoup(self.html, "html.parser")
            return True
        return False

    def extract_tables(self) -> List[pd.DataFrame]:
        """Extract all HTML tables from the page."""
        for flavor in ("lxml", "bs4", "html5lib"):
            try:
                return pd.read_html(io.StringIO(str(self.html)), flavor=flavor)
            except ValueError:
                return []
            except ImportError:
                continue
        return []

    def extract_links(self) -> pd.DataFrame:
        """Extract all links from the page."""
        base_netloc = urlparse(self.url).netloc
        links_data = []
        for link in self.soup.find_all("a", href=True):
            full_url = urljoin(self.url, link["href"])
            links_data.append(
                {
                    "text": link.get_text(strip=True),
                    "url": full_url,
                    "is_external": urlparse(full_url).netloc not in ("", base_netloc),
                }
            )
        return pd.DataFrame(links_data)

    def extract_images(self) -> pd.DataFrame:
        """Extract all images from the page."""
        images_data = []
        for img in self.soup.find_all("img"):
            images_data.append(
                {
                    "alt": img.get("alt", ""),
                    "src": urljoin(self.url, img.get("src", "")),
                    "title": img.get("title", ""),
                }
            )
        return pd.DataFrame(images_data)

    def extract_custom_selector(self, selector: str, attrs: Optional[List[str]] = None) -> pd.DataFrame:
        """Extract data using custom CSS selectors."""
        if not attrs:
            attrs = ["text"]

        elements = self.soup.select(selector)
        data = []

        for element in elements:
            item = {}
            if "text" in attrs:
                item["text"] = element.get_text(strip=True)
            if "href" in attrs:
                item["href"] = urljoin(self.url, element.get("href", "")) if element.get("href") else ""
            if "src" in attrs:
                item["src"] = urljoin(self.url, element.get("src", "")) if element.get("src") else ""
            if "class" in attrs:
                item["class"] = " ".join(element.get("class", []))
            if "id" in attrs:
                item["id"] = element.get("id", "")

            if "all" in attrs:
                for k, v in element.attrs.items():
                    item[k] = " ".join(v) if isinstance(v, list) else v
                item["text"] = element.get_text(strip=True)

            data.append(item)

        return pd.DataFrame(data)

    def extract_structured_data(self) -> List[Dict]:
        """Extract JSON-LD and schema.org structured data."""
        structured_data = []
        for script in self.soup.find_all("script", type="application/ld+json"):
            raw = script.string or script.get_text()
            if not raw:
                continue
            try:
                structured_data.append(json.loads(raw))
            except json.JSONDecodeError:
                continue
        return structured_data

    def extract_meta_data(self) -> pd.DataFrame:
        """Extract meta tags information."""
        meta_data = []
        for meta in self.soup.find_all("meta"):
            meta_info = {
                "name": meta.get("name", ""),
                "property": meta.get("property", ""),
                "content": meta.get("content", ""),
            }
            if meta_info["name"] or meta_info["property"]:
                meta_data.append(meta_info)
        return pd.DataFrame(meta_data)

    def extract_text_content(self, tags: Optional[List[str]] = None) -> pd.DataFrame:
        """Extract text content from specific HTML tags."""
        if not tags:
            tags = ["h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "span", "div"]

        content_data = []
        for tag in tags:
            for element in self.soup.find_all(tag):
                text = element.get_text(strip=True)
                if text:
                    content_data.append(
                        {
                            "tag": tag,
                            "content": text,
                            "length": len(text),
                        }
                    )
        return pd.DataFrame(content_data)


class DataProcessor:
    """Utilities for cleaning and processing scraped data."""

    @staticmethod
    def flatten_columns(df: pd.DataFrame) -> pd.DataFrame:
        """Flatten MultiIndex columns to simple strings."""
        df = df.copy()
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [
                " ".join(
                    [str(level).strip() for level in col if str(level).strip() and str(level) != "nan"]
                ).strip()
                for col in df.columns.values
            ]
        else:
            df.columns = [str(c).strip() for c in df.columns]
        return df

    @staticmethod
    def clean_dataframe(df: pd.DataFrame) -> pd.DataFrame:
        """Clean and optimize DataFrame."""
        df = DataProcessor.flatten_columns(df)
        df = df.drop_duplicates().dropna(how="all").copy()

        for col in df.select_dtypes(include=["object", "string"]).columns:
            series = df[col].where(df[col].notna(), None)
            df[col] = series.map(
                lambda x: re.sub(r"\s+", " ", str(x).replace("\n", " ").replace("\r", " ")).strip()
                if x is not None
                else pd.NA
            )

        df = df.replace({"": pd.NA, "nan": pd.NA, "None": pd.NA})
        return df.dropna(how="all")

    @staticmethod
    def remove_empty_columns(df: pd.DataFrame, threshold: float = 0.8) -> pd.DataFrame:
        """Remove columns with too many missing values."""
        if df.empty:
            return df
        missing_ratio = df.isnull().sum() / len(df)
        cols_to_keep = missing_ratio[missing_ratio < threshold].index
        return df[cols_to_keep].copy()

    @staticmethod
    def detect_column_types(df: pd.DataFrame) -> pd.DataFrame:
        """Auto-detect and convert column types."""
        df = df.copy()
        for col in df.columns:
            try:
                df[col] = pd.to_numeric(df[col])
                continue
            except (ValueError, TypeError):
                pass

            if df[col].dtype == object:
                sample = df[col].dropna().astype(str).head(20)
                if not sample.empty and sample.str.contains(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}").mean() > 0.6:
                    try:
                        df[col] = pd.to_datetime(df[col])
                    except (ValueError, TypeError):
                        pass
        return df

    @staticmethod
    def export_to_csv(df: pd.DataFrame) -> bytes:
        """Export DataFrame to CSV bytes."""
        return DataProcessor.flatten_columns(df).to_csv(index=False).encode("utf-8")

    @staticmethod
    def export_to_excel(df: pd.DataFrame) -> bytes:
        """Export DataFrame to Excel bytes."""
        df_clean = DataProcessor.flatten_columns(df)
        output = io.BytesIO()
        with pd.ExcelWriter(output, engine="openpyxl") as writer:
            df_clean.to_excel(writer, index=False, sheet_name="Scraped Data")
        return output.getvalue()

    @staticmethod
    def export_to_json(df: pd.DataFrame) -> str:
        """Export DataFrame to JSON string."""
        return DataProcessor.flatten_columns(df).to_json(orient="records", indent=2, date_format="iso")

    @staticmethod
    def save_loot(df: pd.DataFrame, prefix: str, export_format: str) -> Path:
        """Save a DataFrame inside MOJO's `mojo_loot/` vault and return its path."""
        LOOT_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        ext_map = {"csv": "csv", "excel": "xlsx", "json": "json"}
        ext = ext_map.get(export_format, "csv")
        target = LOOT_DIR / f"{prefix}_{timestamp}.{ext}"

        if export_format == "csv":
            target.write_bytes(DataProcessor.export_to_csv(df))
        elif export_format == "excel":
            target.write_bytes(DataProcessor.export_to_excel(df))
        else:
            target.write_text(DataProcessor.export_to_json(df), encoding="utf-8")
        return target


class ScraperScheduler:
    """Background scheduler for automated scraping tasks, saving into `mojo_loot/`."""

    def __init__(self):
        self._lock = threading.Lock()
        self.scheduler = BackgroundScheduler()
        self.scheduler.start()
        self.jobs: Dict[str, Dict] = {}

    def add_job(
        self,
        job_id: str,
        url: str,
        interval_minutes: int,
        export_format: str = "csv",
        use_js: bool = False,
        js_engine: str = "auto",
        respect_robots: bool = True,
    ) -> str:
        """Add a new scheduled scraping job."""

        def scrape_job():
            try:
                scraper = AdvancedWebScraper(
                    url,
                    use_js=use_js,
                    js_engine=js_engine,
                    respect_robots=respect_robots,
                    notify_ui=False,
                )
                if scraper.fetch_page():
                    tables = scraper.extract_tables()
                    df = tables[0] if tables else scraper.extract_text_content()
                    df = DataProcessor.clean_dataframe(df)
                    saved_path = DataProcessor.save_loot(df, f"scheduled_{job_id}", export_format)
                    with self._lock:
                        if job_id in self.jobs:
                            self.jobs[job_id]["last_file"] = str(saved_path)
                            self.jobs[job_id]["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                            self.jobs[job_id]["last_status"] = f"Saved {len(df)} rows"
                else:
                    with self._lock:
                        if job_id in self.jobs:
                            self.jobs[job_id]["last_status"] = scraper.last_error or "Fetch failed"
            except Exception as exc:
                with self._lock:
                    if job_id in self.jobs:
                        self.jobs[job_id]["last_status"] = f"Failed: {exc}"

        job = self.scheduler.add_job(
            scrape_job,
            "interval",
            minutes=interval_minutes,
            id=job_id,
            replace_existing=True,
        )

        with self._lock:
            self.jobs[job_id] = {
                "url": url,
                "interval": interval_minutes,
                "format": export_format,
                "next_run": job.next_run_time,
                "last_run": "Pending...",
                "last_status": "Scheduled",
                "last_file": None,
            }

        # Run once immediately in a daemon thread so the villain doesn't wait an hour for first loot
        threading.Thread(target=scrape_job, daemon=True).start()
        return job_id

    def remove_job(self, job_id: str) -> bool:
        """Remove a scheduled job."""
        with self._lock:
            if job_id in self.jobs:
                try:
                    self.scheduler.remove_job(job_id)
                except Exception:
                    pass
                del self.jobs[job_id]
                return True
        return False

    def list_jobs(self) -> Dict[str, Dict]:
        """List all scheduled jobs with refreshed next-run timestamps."""
        with self._lock:
            for job_id, meta in self.jobs.items():
                aps_job = self.scheduler.get_job(job_id)
                if aps_job:
                    meta["next_run"] = aps_job.next_run_time
            return {k: dict(v) for k, v in self.jobs.items()}

    def shutdown(self):
        """Shutdown the scheduler."""
        self.scheduler.shutdown(wait=False)


def _list_loot_files() -> List[Path]:
    if not LOOT_DIR.exists():
        return []
    files = [p for p in LOOT_DIR.iterdir() if p.is_file() and p.suffix.lower() in {".csv", ".xlsx", ".json"}]
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


def _mime_for_path(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".csv":
        return "text/csv"
    if ext == ".xlsx":
        return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return "application/json"


def main():
    st.set_page_config(
        page_title="MOJO the Scraper",
        page_icon="🐵",
        layout="wide",
        initial_sidebar_state="expanded",
    )

    st.markdown(
        """
        <style>
        .main-header {
            font-size: 3rem;
            font-weight: bold;
            color: #5b2c83;
            text-align: center;
            margin-bottom: 0.3rem;
        }
        .sub-header {
            text-align: center;
            color: #2e7d32;
            font-style: italic;
            margin-bottom: 1.5rem;
        }
        .stButton>button {
            width: 100%;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )

    # Initialize session state
    if "scraped_data" not in st.session_state:
        st.session_state.scraped_data = None
    if "scraped_tables" not in st.session_state:
        st.session_state.scraped_tables = None
    if "scheduler" not in st.session_state:
        st.session_state.scheduler = ScraperScheduler()
    if "scraping_history" not in st.session_state:
        st.session_state.scraping_history = []

    st.markdown('<div class="main-header">🐵 MOJO the Scraper</div>', unsafe_allow_html=True)
    st.markdown(
        '<div class="sub-header">“The great MOJO cannot be stopped! He will collect ALL THE DATA!”</div>',
        unsafe_allow_html=True,
    )
    st.markdown("---")

    # Sidebar - Configuration
    with st.sidebar:
        st.header("⚙️ Mojo's Control Lair")

        url = st.text_input(
            "🌐 Target Website URL",
            placeholder="https://en.wikipedia.org/wiki/List_of_countries_by_population",
            help="Enter the URL of the website you want to scrape",
        )

        use_js = st.checkbox(
            "🔄 Render JavaScript pages",
            value=False,
            help="Uses Playwright (preferred) or Selenium fallback for dynamic websites",
        )

        js_engine = "auto"
        if use_js:
            engine_labels = {
                "Auto (Playwright → Selenium)": "auto",
                "Playwright (Chromium)": "playwright",
                "Selenium (Chrome)": "selenium",
            }
            choice = st.selectbox("🧠 JS Engine:", list(engine_labels.keys()))
            js_engine = engine_labels[choice]
            st.caption(
                f"Engines detected — Playwright: {'✅' if PLAYWRIGHT_AVAILABLE else '❌'} | "
                f"Selenium: {'✅' if SELENIUM_AVAILABLE else '❌'}"
            )

        st.subheader("📊 Extraction Method")
        extraction_method = st.selectbox(
            "Choose extraction method:",
            [
                "Auto-detect Tables",
                "Extract Links",
                "Extract Images",
                "Extract Text Content",
                "Custom CSS Selector",
                "Meta Tags",
                "Structured Data (JSON-LD)",
            ],
        )

        custom_selector = None
        custom_attrs = None
        if extraction_method == "Custom CSS Selector":
            custom_selector = st.text_input(
                "CSS Selector",
                placeholder="div.product, .item, #main-content",
                help="Enter CSS selector (e.g., 'div.classname', '#id', 'tag')",
            )
            custom_attrs = st.multiselect(
                "Attributes to extract:",
                ["text", "href", "src", "class", "id", "all"],
                default=["text"],
            )

        text_tags = None
        if extraction_method == "Extract Text Content":
            text_tags = st.multiselect(
                "Select HTML tags:",
                ["h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "span", "div", "a"],
                default=["h1", "h2", "h3", "p"],
            )

        st.divider()

        st.subheader("🧹 Data Cleaning")
        clean_data = st.checkbox("Clean whitespace & duplicates", value=True)
        remove_empty = st.checkbox("Remove mostly-empty columns", value=True)
        auto_convert_types = st.checkbox("Auto-detect data types", value=True)

        st.divider()

        st.subheader("🎩 Polite Villainy & Rate Limits")
        respect_robots = not st.checkbox(
            "😈 Evil Override: Ignore robots.txt",
            value=False,
            help="By default, Mojo checks robots.txt politely. Check this only on sites you have permission to test.",
        )
        delay = st.slider(
            "Delay before request (seconds)",
            min_value=0.0,
            max_value=10.0,
            value=1.0,
            step=0.5,
            help="Polite pause before fetching so servers stay happy",
        )
        retries = st.number_input(
            "Automatic retries on network hiccups",
            min_value=0,
            max_value=5,
            value=3,
        )

    tab1, tab2, tab3, tab4 = st.tabs(["🔍 Scrape", "📅 Schedule & Loot", "📊 Data Analysis", "📚 History"])

    # TAB 1: Scraping
    with tab1:
        col1, col2 = st.columns([3, 1])

        with col1:
            scrape_button = st.button("🚀 Start Scraping", type="primary", use_container_width=True)

        with col2:
            if st.session_state.scraped_data is not None:
                if st.button("🗑️ Clear Data", use_container_width=True):
                    st.session_state.scraped_data = None
                    st.session_state.scraped_tables = None
                    st.rerun()

        if scrape_button and url:
            with st.spinner("🕸️ Mojo is weaving his web..."):
                if delay > 0:
                    time.sleep(delay)

                scraper = AdvancedWebScraper(
                    url,
                    use_js=use_js,
                    js_engine=js_engine,
                    respect_robots=respect_robots,
                    retries=int(retries),
                )

                if scraper.fetch_page():
                    st.success(f"✅ Page captured via **{scraper.renderer_used or 'HTTP'}**!")
                    df = None
                    st.session_state.scraped_tables = None

                    try:
                        if extraction_method == "Auto-detect Tables":
                            tables = scraper.extract_tables()
                            if tables:
                                cleaned_tables = [DataProcessor.flatten_columns(t) for t in tables]
                                st.session_state.scraped_tables = cleaned_tables
                                df = cleaned_tables[0]
                                st.success(f"✅ Found {len(cleaned_tables)} table(s)!")
                            else:
                                st.warning("⚠️ No HTML tables found on this page. Try another extraction method.")

                        elif extraction_method == "Extract Links":
                            df = scraper.extract_links()
                            st.success(f"✅ Extracted {len(df)} links")

                        elif extraction_method == "Extract Images":
                            df = scraper.extract_images()
                            st.success(f"✅ Extracted {len(df)} images")

                        elif extraction_method == "Extract Text Content":
                            df = scraper.extract_text_content(text_tags)
                            st.success(f"✅ Extracted {len(df)} text elements")

                        elif extraction_method == "Custom CSS Selector":
                            if not custom_selector:
                                st.warning("⚠️ Please enter a CSS selector in the sidebar.")
                            else:
                                df = scraper.extract_custom_selector(custom_selector, custom_attrs)
                                st.success(f"✅ Extracted {len(df)} elements")

                        elif extraction_method == "Meta Tags":
                            df = scraper.extract_meta_data()
                            st.success(f"✅ Extracted {len(df)} meta tags")

                        elif extraction_method == "Structured Data (JSON-LD)":
                            structured = scraper.extract_structured_data()
                            if structured:
                                st.json(structured)
                                try:
                                    df = pd.json_normalize(structured)
                                except Exception:
                                    st.info("Structured data displayed above (nested format cannot be flattened).")
                            else:
                                st.warning("⚠️ No JSON-LD structured data found")

                        if df is not None and not df.empty:
                            processor = DataProcessor()
                            if clean_data:
                                df = processor.clean_dataframe(df)
                            if remove_empty:
                                df = processor.remove_empty_columns(df)
                            if auto_convert_types:
                                df = processor.detect_column_types(df)

                            st.session_state.scraped_data = df
                            st.session_state.scraping_history.append(
                                {
                                    "timestamp": datetime.now(),
                                    "url": scraper.url,
                                    "method": extraction_method,
                                    "renderer": scraper.renderer_used or "requests",
                                    "rows": len(df),
                                    "columns": len(df.columns),
                                }
                            )
                    except Exception as exc:
                        st.error(f"❌ Error during extraction: {exc}")

        elif scrape_button and not url:
            st.warning("⚠️ Please enter a target URL first!")

        # Allow switching between multiple detected tables without re-scraping
        if st.session_state.scraped_tables and len(st.session_state.scraped_tables) > 1:
            tables = st.session_state.scraped_tables
            table_idx = st.selectbox(
                "📑 Multiple tables detected — pick your prize:",
                range(len(tables)),
                format_func=lambda idx: f"Table {idx + 1} ({tables[idx].shape[0]} rows × {tables[idx].shape[1]} cols)",
            )
            chosen = tables[table_idx]
            if clean_data:
                chosen = DataProcessor.clean_dataframe(chosen)
            if remove_empty:
                chosen = DataProcessor.remove_empty_columns(chosen)
            if auto_convert_types:
                chosen = DataProcessor.detect_column_types(chosen)
            st.session_state.scraped_data = chosen

        if st.session_state.scraped_data is not None:
            df = st.session_state.scraped_data

            st.divider()
            st.subheader("📊 Scraped Data Preview")

            col1, col2, col3, col4 = st.columns(4)
            with col1:
                st.metric("Rows", len(df))
            with col2:
                st.metric("Columns", len(df.columns))
            with col3:
                st.metric("Missing Values", int(df.isnull().sum().sum()))
            with col4:
                st.metric("Memory", f"{df.memory_usage(deep=True).sum() / 1024:.1f} KB")

            st.dataframe(df, use_container_width=True, height=400)

            st.divider()
            st.subheader("💾 Download or Stash Your Loot")

            col1, col2, col3, col4 = st.columns(4)
            processor = DataProcessor()
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

            with col1:
                st.download_button(
                    label="📄 Download CSV",
                    data=processor.export_to_csv(df),
                    file_name=f"mojo_data_{stamp}.csv",
                    mime="text/csv",
                    use_container_width=True,
                )

            with col2:
                st.download_button(
                    label="📊 Download Excel",
                    data=processor.export_to_excel(df),
                    file_name=f"mojo_data_{stamp}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True,
                )

            with col3:
                st.download_button(
                    label="📋 Download JSON",
                    data=processor.export_to_json(df),
                    file_name=f"mojo_data_{stamp}.json",
                    mime="application/json",
                    use_container_width=True,
                )

            with col4:
                if st.button("🏦 Save to `mojo_loot/`", use_container_width=True):
                    saved = processor.save_loot(df, "manual_scrape", "csv")
                    st.success(f"Stashed at `{saved.relative_to(LOOT_DIR.parent)}`!")

    # TAB 2: Scheduling & Mojo Loot Vault
    with tab2:
        st.subheader("📅 Schedule Recurring Scrapes")

        col1, col2 = st.columns([2, 1])

        with col1:
            schedule_url = st.text_input(
                "URL to scrape automatically",
                placeholder="https://en.wikipedia.org/wiki/List_of_countries_by_population",
            )
            schedule_interval = st.number_input(
                "Scraping interval (minutes)",
                min_value=1,
                max_value=1440,
                value=60,
                help="How often Mojo should raid this page",
            )
            schedule_format = st.selectbox("Export format", ["csv", "excel", "json"])
            schedule_js = st.checkbox(
                "Use JavaScript rendering (Playwright / Selenium)",
                value=False,
                key="schedule_js",
            )

            if st.button("➕ Add Scheduled Job", type="primary"):
                if schedule_url:
                    job_id = f"job_{int(time.time())}"
                    st.session_state.scheduler.add_job(
                        job_id=job_id,
                        url=schedule_url,
                        interval_minutes=int(schedule_interval),
                        export_format=schedule_format,
                        use_js=schedule_js,
                        respect_robots=respect_robots,
                    )
                    st.success(f"✅ Job `{job_id}` scheduled! Outputs save cleanly into `mojo_loot/`.")
                    st.rerun()
                else:
                    st.warning("⚠️ Please enter a URL")

        with col2:
            st.info(
                """
                **🍌 Mojo's Loot Vault (`mojo_loot/`)**

                - Scheduled jobs run in the background (plus an immediate initial run)
                - Every capture is neatly stored inside `mojo_loot/` instead of cluttering your folder
                - Download the latest loot right below!
                """
            )

        st.divider()
        st.subheader("📋 Active Scheduled Jobs")

        jobs = st.session_state.scheduler.list_jobs()
        if jobs:
            for job_id, job_info in jobs.items():
                with st.expander(f"🔄 {job_id} — {job_info['url']}", expanded=True):
                    c1, c2, c3 = st.columns([2, 2, 1])
                    with c1:
                        st.write(f"**Interval:** every {job_info['interval']} min ({job_info['format'].upper()})")
                        st.write(f"**Status:** {job_info.get('last_status', 'Scheduled')}")
                    with c2:
                        st.write(f"**Last Run:** {job_info.get('last_run', 'Pending...')}")
                        st.write(f"**Next Run:** {job_info.get('next_run')}")
                    with c3:
                        if st.button("🗑️ Remove", key=f"remove_{job_id}"):
                            st.session_state.scheduler.remove_job(job_id)
                            st.rerun()
        else:
            st.info("No scheduled jobs yet. Add one above!")

        st.divider()
        st.subheader("💰 Mojo's Loot Vault (`mojo_loot/`)")
        loot_files = _list_loot_files()
        if loot_files:
            latest = loot_files[0]
            c_latest, c_pick = st.columns([1, 2])
            with c_latest:
                st.download_button(
                    label=f"⬇️ Download Latest ({latest.name})",
                    data=latest.read_bytes(),
                    file_name=latest.name,
                    mime=_mime_for_path(latest),
                    type="primary",
                    use_container_width=True,
                )
            with c_pick:
                chosen_loot = st.selectbox(
                    "Or choose an earlier file from `mojo_loot/`:",
                    loot_files,
                    format_func=lambda p: f"{p.name} ({p.stat().st_size / 1024:.1f} KB)",
                )
                st.download_button(
                    label=f"📄 Download Selected ({chosen_loot.name})",
                    data=chosen_loot.read_bytes(),
                    file_name=chosen_loot.name,
                    mime=_mime_for_path(chosen_loot),
                    use_container_width=True,
                )
        else:
            st.caption("`mojo_loot/` is currently empty — run a scheduled job or click 'Save to mojo_loot/' after scraping.")

    # TAB 3: Data Analysis
    with tab3:
        if st.session_state.scraped_data is not None:
            df = st.session_state.scraped_data
            st.subheader("📊 Data Analysis & Visualization")

            numeric_cols = df.select_dtypes(include=["number"]).columns.tolist()
            if numeric_cols:
                st.write("### Numeric Column Statistics")
                selected_col = st.selectbox("Select numeric column to analyze:", numeric_cols)
                col1, col2, col3, col4 = st.columns(4)
                with col1:
                    st.metric("Mean", f"{df[selected_col].mean():.2f}")
                with col2:
                    st.metric("Median", f"{df[selected_col].median():.2f}")
                with col3:
                    st.metric("Std Dev", f"{df[selected_col].std():.2f}")
                with col4:
                    st.metric("Max", f"{df[selected_col].max():.2f}")

                fig = px.histogram(df, x=selected_col, title=f"Distribution of {selected_col}", nbins=30)
                st.plotly_chart(fig, use_container_width=True)

            categorical_cols = df.select_dtypes(include=["object", "string"]).columns.tolist()
            if categorical_cols:
                st.write("### Top Values in Categorical Columns")
                cat_col = st.selectbox("Select text column:", categorical_cols)
                value_counts = df[cat_col].dropna().value_counts().head(10)
                if not value_counts.empty:
                    fig = px.bar(
                        x=value_counts.index.astype(str),
                        y=value_counts.values,
                        title=f"Top 10 values in {cat_col}",
                        labels={"x": cat_col, "y": "Count"},
                    )
                    st.plotly_chart(fig, use_container_width=True)

            st.write("### Missing Values Analysis")
            missing_data = df.isnull().sum()
            missing_df = pd.DataFrame(
                {
                    "Column": missing_data.index.astype(str),
                    "Missing Count": missing_data.values,
                    "Missing %": (missing_data.values / max(len(df), 1) * 100).round(2),
                }
            )
            fig = px.bar(
                missing_df,
                x="Column",
                y="Missing %",
                title="Missing Values by Column",
                color="Missing %",
                color_continuous_scale="Reds",
            )
            st.plotly_chart(fig, use_container_width=True)

            st.write("### Data Quality Score")
            total_cells = max(len(df) * len(df.columns), 1)
            completeness = (1 - df.isnull().sum().sum() / total_cells) * 100
            uniqueness = (df.nunique().sum() / total_cells) * 100

            col1, col2 = st.columns(2)
            with col1:
                fig = go.Figure(
                    go.Indicator(
                        mode="gauge+number",
                        value=completeness,
                        title={"text": "Completeness (%)"},
                        gauge={
                            "axis": {"range": [0, 100]},
                            "bar": {"color": "#5b2c83"},
                            "steps": [
                                {"range": [0, 50], "color": "#f2dede"},
                                {"range": [50, 80], "color": "#fcf8e3"},
                                {"range": [80, 100], "color": "#dff0d8"},
                            ],
                        },
                    )
                )
                st.plotly_chart(fig, use_container_width=True)

            with col2:
                fig = go.Figure(
                    go.Indicator(
                        mode="gauge+number",
                        value=uniqueness,
                        title={"text": "Uniqueness (%)"},
                        gauge={
                            "axis": {"range": [0, 100]},
                            "bar": {"color": "#2e7d32"},
                            "steps": [
                                {"range": [0, 30], "color": "lightgray"},
                                {"range": [30, 70], "color": "gray"},
                                {"range": [70, 100], "color": "lightgreen"},
                            ],
                        },
                    )
                )
                st.plotly_chart(fig, use_container_width=True)
        else:
            st.info("👆 Scrape some data first to see analysis!")

    # TAB 4: History
    with tab4:
        st.subheader("📚 Scraping History")
        if st.session_state.scraping_history:
            history_df = pd.DataFrame(st.session_state.scraping_history)
            st.dataframe(
                history_df,
                use_container_width=True,
                column_config={
                    "timestamp": st.column_config.DatetimeColumn("Timestamp", format="DD/MM/YYYY HH:mm:ss"),
                    "url": st.column_config.TextColumn("URL", width="large"),
                    "method": "Extraction Method",
                    "renderer": "Engine",
                    "rows": st.column_config.NumberColumn("Rows", format="%d"),
                    "columns": st.column_config.NumberColumn("Columns", format="%d"),
                },
            )

            st.divider()
            col1, col2, col3 = st.columns(3)
            with col1:
                st.metric("Total Scrapes", len(history_df))
            with col2:
                st.metric("Total Rows Scraped", int(history_df["rows"].sum()))
            with col3:
                st.metric("Unique URLs", int(history_df["url"].nunique()))

            if st.button("🗑️ Clear History", type="secondary"):
                st.session_state.scraping_history = []
                st.rerun()
        else:
            st.info("No scraping history yet. Start scraping to see history!")

    st.divider()
    st.markdown(
        """
        <div style='text-align: center; color: gray; padding: 1.5rem;'>
            <p><strong>⚠️ Friendly Reminder:</strong></p>
            <p>You better do a useful project bro, I almost died to make this tool</p>
            <p>Have a good project 😁</p>
        </div>
        """,
        unsafe_allow_html=True,
    )


if __name__ == "__main__":
    main()
