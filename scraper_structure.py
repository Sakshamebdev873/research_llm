import hashlib
import json
import time
import logging
from datetime import datetime
from urllib.parse import urljoin
import requests
from requests.adapters import HTTPAdapter, Retry
from bs4 import BeautifulSoup
import feedparser
import psycopg2
from googleapiclient.discovery import build

# -----------------------------
# Logging (console-friendly)
# -----------------------------
logger = logging.getLogger("CourseScraper")
if not logger.handlers:
    _h = logging.StreamHandler()
    _fmt = logging.Formatter("[%(levelname)s] %(asctime)s - %(message)s")
    _h.setFormatter(_fmt)
    logger.addHandler(_h)
logger.setLevel(logging.INFO)

# -----------------------------
# CourseScraper (API-first, Postgres-integrated)
# -----------------------------
class CourseScraper:
    def __init__(self, postgres_conn_str, youtube_api_key, scraperapi_key, serpapi_key):
        # Postgres connection
        try:
            self.conn = psycopg2.connect(postgres_conn_str)
            self.cursor = self.conn.cursor()
            self._create_tables()
        except Exception as e:
            logger.error(f"Failed to connect to Postgres: {e}")
            self.conn = None
            self.cursor = None

        # API keys
        self.youtube_api_key = youtube_api_key
        self.scraperapi_key = scraperapi_key
        self.serpapi_key = serpapi_key

        # HTTP session with retries
        self.session = requests.Session()
        retries = Retry(
            total=3, backoff_factor=0.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=("GET", "HEAD")
        )
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/118.0 Safari/537.36"
        })
        self.session.mount("https://", HTTPAdapter(max_retries=retries))
        self.session.mount("http://", HTTPAdapter(max_retries=retries))

        # Sources: APIs + RSS + ScraperAPI
        self.websites = {
    "youtube_ml": {
        "mode": "youtube_api",
        "query": "python programming tutorial",
        "limit": 10
    },
    "oer_commons": {
        "mode": "oer_api",
        "query": "python programming",
        "limit": 10
    },
    "medium_ml": {
        "mode": "rss",
        "url": "https://medium.com/feed/tag/machine-learning",
        "limit": 5
    },
    "freecodecamp_webdev": {
        "mode": "rss",
        "url": "https://www.freecodecamp.org/news/tag/web-development/rss/",
        "limit": 5
    },
    "mit_ocw": {
        "mode": "scraperapi",
        "url": "https://ocw.mit.edu/courses/",
        "selectors": {
            "container": "article.course-card",
            "headline": ".course-title a",
            "description": ".course-description",
            "link": ".course-title a",
            "image": ".course-image img"
        },
        "limit": 5
    },
    "mit_ocw_rss": {  # Fallback RSS
        "mode": "rss",
        "url": "https://ocw.mit.edu/rss",
        "limit": 5
    },
    "serp_edu": {
        "mode": "serpapi",
        "query": "python programming syllabus site:*.edu",
        "limit": 5
    }
}
        self.MAX_TEXT_LEN = 800
        self.PER_SITE_DELAY = 1.0
        logger.info("CourseScraper (API-first, Postgres-integrated) initialized.")

    def _create_tables(self):
        """Create Postgres tables for syllabi and resources"""
        try:
            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS resources (
                    id SERIAL PRIMARY KEY,
                    url VARCHAR(255) UNIQUE,
                    title TEXT,
                    content_type VARCHAR(50),
                    topic VARCHAR(100),
                    fetched_at TIMESTAMP,
                    metadata JSONB
                )
            """)
            self.conn.commit()
        except Exception as e:
            logger.error(f"Failed to create tables: {e}")
            self.conn.rollback()

    def _truncate(self, text: str, n: int) -> str:
        text = (text or "").strip()
        return text if len(text) <= n else text[:n] + "…"

    def generate_article_id(self, url, headline):
        base = f"{url}_{headline}".encode("utf-8", errors="ignore")
        return hashlib.md5(base).hexdigest()

    def categorize_text(self, text):
        """Simple keyword-based categorization"""
        categories = [
            "machine learning", "data science", "web development",
            "cloud computing", "cybersecurity", "artificial intelligence",
            "blockchain", "software engineering", "devops",
            "mobile development", "database systems", "big data"
        ]
        text_low = (text or "").lower()
        for cat in categories:
            key = cat.split()[0]
            if key in text_low:
                return {"category": cat, "confidence": 0.8}
        return {"category": "general", "confidence": 0.5}

    def structure_course_content(self, text):
        """Simplified structure extraction"""
        try:
            words = [w for w in text.split() if w.istitle() and len(w) > 3][:6]
            text_length = len(text)
            difficulty = "advanced" if text_length > 1000 else "intermediate" if text_length > 500 else "beginner"
            estimated_time = max(1, text_length // 500)
            return {
                "topic": text.split(".")[0][:80] or text[:60],
                "subtopics": words,
                "prerequisites": [],
                "difficulty": difficulty,
                "learning_objectives": [self._truncate(text, 120)],
                "estimated_time": estimated_time,
            }
        except Exception as e:
            logger.debug(f"structure_course_content fallback: {e}")
            return {
                "topic": text[:60],
                "subtopics": [],
                "prerequisites": [],
                "difficulty": "beginner",
                "learning_objectives": [self._truncate(text, 120)],
                "estimated_time": 1,
            }

    def save_courses_to_json(self, courses, filename="courses_output.json"):
        """Save courses to JSON for inspection"""
        try:
            serializable_courses = []
            for course in courses:
                serializable_course = course.copy()
                for key, value in serializable_course.items():
                    if isinstance(value, (set, datetime)):
                        serializable_course[key] = str(value)
                serializable_courses.append(serializable_course)
            with open(filename, 'w', encoding='utf-8') as f:
                json.dump(serializable_courses, f, indent=2, ensure_ascii=False)
            logger.info(f"Saved {len(courses)} courses to {filename}")
            return True
        except Exception as e:
            logger.error(f"Failed to save JSON: {e}")
            return False

    # -----------------------------
    # Fetchers
    # -----------------------------
    def _fetch_youtube_api(self, query, limit=10):
        try:
            youtube = build('youtube', 'v3', developerKey=self.youtube_api_key)
            response = youtube.search().list(
                q=query, part='snippet', maxResults=limit, type='video'
            ).execute()
            items = []
            for item in response['items']:
                title = item['snippet']['title']
                description = item['snippet']['description']
                video_id = item['id']['videoId']
                items.append({
                    "headline": title,
                    "description": description,
                    "url": f"https://youtube.com/watch?v={video_id}",
                    "image": item['snippet']['thumbnails']['default']['url']
                })
            return items
        except Exception as e:
            logger.warning(f"YouTube API fetch failed: {e}")
            return []

    def _fetch_oer_api(self, query, limit=10):
        try:
        # Use updated endpoint with proper query parameters
            response = self.session.get(
            f"https://www.oercommons.org/api/search?query={query}&size={limit}&sort=relevance",
            timeout=15
            )
            response.raise_for_status()
        
        # Log raw response for debugging
            logger.debug(f"OER Commons raw response: {response.text[:200]}")
        
        # Check if response is JSON
            try:
                data = response.json()
            except ValueError as json_err:
                logger.error(f"OER Commons JSON parse failed: {json_err}")
                return []
            
            items = []
            for item in data.get('results', [])[:limit]:
                items.append({
                "headline": item.get('title', ''),
                "description": item.get('description', '') or item.get('abstract', '') or '',
                "url": item.get('url', '') or item.get('link', ''),
                "image": item.get('thumbnail_url', '') or item.get('image', '') or ''
            })
            return items
        except requests.exceptions.RequestException as e:
            logger.warning(f"OER Commons API fetch failed: {e}")
        return []
    def _fetch_rss(self, url, limit=5):
        try:
            feed = feedparser.parse(url)
            items = []
            for entry in feed.entries[:limit]:
                title = entry.get("title", "").strip()
                summary = entry.get("summary", "")
                if summary:
                    summary = BeautifulSoup(summary, "html.parser").get_text(" ", strip=True)
                link = entry.get("link", "")
                img = entry.get("media_content", [{}])[0].get("url", "") or ""
                items.append({
                    "headline": title,
                    "description": summary,
                    "url": link,
                    "image": img
                })
            return items
        except Exception as e:
            logger.warning(f"RSS fetch failed for {url}: {e}")
            return []

    def _fetch_scraperapi(self, url, selectors, limit=5):
        try:
            payload = {'api_key': self.scraperapi_key, 'url': url, 'render': 'true', 'timeout': 30000}  # 30s timeout
            response = self.session.get('https://api.scraperapi.com', params=payload, timeout=30)
            response.raise_for_status()
            logger.debug(f"ScraperAPI response for {url}: {response.status_code}")
            soup = BeautifulSoup(response.text, "html.parser")
            items = []
            containers = soup.select(selectors.get("container", "div.course-listing"))
            for c in containers[:limit]:
                headline_elem = c.select_one(selectors.get("headline", "h3 a")) or c
                desc_elem = c.select_one(selectors.get("description", "p")) or c
                link_elem = c.select_one(selectors.get("link", "h3 a")) or c
                img_elem = c.select_one(selectors.get("image", "img")) or c
                headline = headline_elem.get_text(strip=True) if headline_elem else ""
                description = desc_elem.get_text(strip=True) if desc_elem else ""
                link = urljoin(url, link_elem.get("href", "")) if link_elem.get("href") else url
                img = urljoin(url, img_elem.get("src", "")) if img_elem.get("src") else ""
                if headline:
                    items.append({
                    "headline": headline,
                    "description": description,
                    "url": link,
                    "image": img
                    })
            logger.info(f"Fetched {len(items)} items from {url}")
            return items
        except requests.exceptions.RequestException as e:
            logger.warning(f"ScraperAPI fetch failed for {url}: {e}")
            return []
    def _fetch_serpapi(self, query, limit=5):
        try:
            response = self.session.get(
                'https://serpapi.com/search',
                params={
                    'api_key': self.serpapi_key,
                    'engine': 'google',
                    'q': query,
                    'num': limit
                },
                timeout=15
            )
            response.raise_for_status()
            data = response.json()
            items = []
            for result in data.get('organic_results', [])[:limit]:
                items.append({
                    "headline": result.get('title', ''),
                    "description": result.get('snippet', ''),
                    "url": result.get('link', ''),
                    "image": result.get('thumbnail', '') or ''
                })
            return items
        except Exception as e:
            logger.warning(f"SerpAPI fetch failed: {e}")
            return []

    # -----------------------------
    # Scraping Orchestration
    # -----------------------------
    def scrape_site(self, key, cfg, user_query=None):
        if not cfg:
            return []
        mode = cfg.get("mode", "rss")
        url = cfg.get("url")
        query = user_query or cfg.get("query", "")
        limit = int(cfg.get("limit", 5))
        logger.info(f"Scraping {key} ({mode}) → {url or query}")
        try:
            if mode == "youtube_api":
                raw = self._fetch_youtube_api(query, limit)
            elif mode == "oer_api":
                raw = self._fetch_oer_api(query, limit)
            elif mode == "rss":
                raw = self._fetch_rss(url, limit)
            elif mode == "scraperapi":
                raw = self._fetch_scraperapi(url, cfg.get("selectors", {}), limit)
            elif mode == "serpapi":
                raw = self._fetch_serpapi(query, limit)
            else:
                return []
            courses = []
            for it in raw:
                headline = it.get("headline", "").strip()
                description = it.get("description", "").strip()
                link = it.get("url", "").strip()
                img = it.get("image", "").strip()
                if not headline or not link:
                    continue
                full_text = f"{headline}. {description}".strip() or headline
                structured = self.structure_course_content(full_text)
                category = self.categorize_text(full_text)
                courses.append({
                    "topic": structured.get("topic", headline),
                    "subtopics": structured.get("subtopics", []),
                    "prerequisites": structured.get("prerequisites", []),
                    "difficulty": structured.get("difficulty", "beginner"),
                    "learning_objectives": structured.get("learning_objectives", []),
                    "estimated_time": structured.get("estimated_time", 1),
                    "url": link,
                    "image": img,
                    "source": url or query,
                    "scraped_at": datetime.now().isoformat(timespec="seconds"),
                    "categories": category,
                })
            logger.info(f"→ {len(courses)} items from {key}")
            return courses
        except Exception as e:
            logger.error(f"Scraping failed for {key}: {e}")
            return []

    def store_in_postgres(self, courses):
        if not courses or not self.cursor:
            logger.warning("No courses to store or Postgres not available")
            return 0
        stored = 0
        for c in courses:
            try:
                self.cursor.execute("""
                    INSERT INTO resources (url, title, content_type, topic, fetched_at, metadata)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (url) DO UPDATE SET
                        title = EXCLUDED.title,
                        content_type = EXCLUDED.content_type,
                        topic = EXCLUDED.topic,
                        fetched_at = EXCLUDED.fetched_at,
                        metadata = EXCLUDED.metadata
                """, (
                    c['url'],
                    c['topic'],
                    c['categories']['category'],
                    c['topic'],
                    c['scraped_at'],
                    json.dumps({
                        "subtopics": c['subtopics'],
                        "difficulty": c['difficulty'],
                        "learning_objectives": c['learning_objectives'],
                        "estimated_time": c['estimated_time'],
                        "image": c['image'],
                        "source": c['source']
                    })
                ))
                stored += 1
            except Exception as e:
                logger.debug(f"Store skip: {e}")
                continue
        self.conn.commit()
        logger.info(f"Stored {stored} resources in Postgres")
        return stored

    def scrape_all_websites(self, user_query=None):
        all_courses = []
        logger.info("Starting scrape of all websites...")
        for key, cfg in self.websites.items():
            try:
                logger.info(f"Processing {key}...")
                courses = self.scrape_site(key, cfg, user_query)
                if courses:
                    stored = self.store_in_postgres(courses)
                    logger.info(f"Stored {stored} resources from {key}")
                    all_courses.extend(courses)
                time.sleep(self.PER_SITE_DELAY)
            except Exception as e:
                logger.error(f"Site {key} failed: {e}")
                continue
        logger.info(f"Total collected: {len(all_courses)}")
        if all_courses:
            self.save_courses_to_json(all_courses)
        return all_courses

    def search_courses(self, query, top_k=5):
        if not self.cursor:
            logger.warning("Postgres not available for search")
            return []
        try:
            self.cursor.execute("""
                SELECT title, topic, url, metadata->>'difficulty' AS difficulty
                FROM resources
                WHERE topic ILIKE %s OR metadata->>'subtopics' ILIKE %s
                ORDER BY fetched_at DESC
                LIMIT %s
            """, (f"%{query}%", f"%{query}%", top_k))
            results = self.cursor.fetchall()
            items = [
                {
                    "topic": r[1],
                    "difficulty": r[3],
                    "url": r[2],
                    "score": 1.0  # Simplified scoring
                } for r in results
            ]
            return items
        except Exception as e:
            logger.error(f"Search failed: {e}")
            return []

def main():
    logger.info("Starting CourseScraper...")
    # Replace with your credentials
    scraper = CourseScraper( 
        postgres_conn_str="postgresql://neondb_owner:npg_SROwBX2zN0br@ep-sweet-hat-adx8xf1f-pooler.c-2.us-east-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require",
        youtube_api_key="AIzaSyCI6yaHBJ4vqqJSxoNhTY-ta1MO5RdhARs", 
        scraperapi_key="b3633da5e2639aaa479f2065349df30b", 
        serpapi_key="1d479e5b3bce922580049a719fc9a1875ca6d7ec846d98b359f68a7ada34f18f" 
        )
    try:
        # Example user query for dynamic fetching
        all_courses = scraper.scrape_all_websites(user_query="python programming")
        logger.info(f"Scraping completed! Found {len(all_courses)} courses.")
        if all_courses:
            scraper.save_courses_to_json(all_courses, "final_courses_output.json")
            logger.info("Final JSON output saved as 'final_courses_output.json'")
        search_results = scraper.search_courses("python programming", top_k=3)
        logger.info(f"Search test found {len(search_results)} results")
        for i, result in enumerate(search_results):
            logger.info(f"Result {i+1}: {result['topic']} (score: {result['score']:.3f})")
    except Exception as e:
        logger.error(f"Main execution failed: {e}")
        import traceback
        traceback.print_exc()
    finally:
        if scraper.conn:
            scraper.conn.close()

if __name__ == "__main__":
    main()
