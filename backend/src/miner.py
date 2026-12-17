from __future__ import annotations
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.common.exceptions import NoSuchElementException, TimeoutException
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
import logging
import re
from tqdm import tqdm
from tqdm.contrib.logging import logging_redirect_tqdm
from datetime import datetime
from classes.job import Job

log = logging.getLogger(__name__)


_DATE_FORMATS = ['%d/%m/%Y', '%Y-%m-%d', '%d %b %Y', '%b %d, %Y', '%B %d, %Y']
_DATE_PREFIXES = ('Posted ', 'Closing ', 'Added ', 'Closes ')


def _parse_date(text: str) -> datetime | None:
    text = text.strip()
    for prefix in _DATE_PREFIXES:
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


class JobScraper:
    """
    Scrapes IT jobs from myjob.mu website
    """

    def __init__(self, scraped_urls: list[str], limit: int = -1) -> None:
        """
        Creates an instance of a scraper.

        Args:
            scraped_urls (list): A list of job URLs previously scraped. These
            jobs will be skipped. If an empty list is passed, all jobs found
            will be processed.

            limit (int): Maximum number of jobs that must be scraped. Default
            value of -1 means there's no limit.
        """

        self.scraped_urls: set[str] = set(scraped_urls)
        self.limit: int = limit
        self.default_url: str = 'https://www.myjob.mu/jobs/information-technology'

        # max seconds to wait for an element or new content to appear
        self.load_duration: int = 15  # ! Avoid decreasing this value

        chrome_options = Options()
        chrome_options.add_argument('--no-sandbox')
        chrome_options.add_argument('--disable-dev-shm-usage')
        chrome_options.add_argument('--headless')

        self.driver: webdriver.Chrome = webdriver.Chrome(options=chrome_options)

        self.new_jobs: list[Job] = []

    def _wait_for(self, css_selector: str) -> None:
        """Block until an element matching css_selector is present in the DOM."""
        WebDriverWait(self.driver, self.load_duration).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, css_selector))
        )

    def _wait_for_more_elements(self, css_selector: str, current_count: int) -> None:
        """Block until the number of elements matching css_selector exceeds current_count, or timeout."""
        try:
            WebDriverWait(self.driver, self.load_duration).until(
                lambda d: len(d.find_elements(By.CSS_SELECTOR, css_selector)) > current_count
            )
        except TimeoutException:
            pass  # no new content appeared — scroll loop will detect the stall

    def _scroll_last_job_into_view(self) -> None:
        # scrollIntoView triggers Intersection Observers used by infinite-scroll
        # implementations; window.scrollTo bypasses them
        elements = self.driver.find_elements(By.CSS_SELECTOR, 'a[href*="/job/"]')
        if elements:
            self.driver.execute_script('arguments[0].scrollIntoView()', elements[-1])

    def collect_job_urls(self) -> list[str]:
        """
        Loads the IT jobs listing page and scrolls until no new jobs appear.

        Returns:
            list[str]: Job URLs not already in scraped_urls.
        """
        log.info('Loading listing page: %s', self.default_url)
        self.driver.get(self.default_url)
        self._wait_for('a[href*="/job/"]')

        job_pattern = re.compile(r'/job/\d+')
        seen: set[str] = set()
        scroll_count = 0
        stalls = 0
        max_stalls = 3  # retries before trusting that the listing has ended

        while True:
            prev_count = len(seen)
            element_count = len(self.driver.find_elements(By.CSS_SELECTOR, 'a[href*="/job/"]'))

            for a in self.driver.find_elements(By.CSS_SELECTOR, 'a[href*="/job/"]'):
                href = a.get_attribute('href') or ''
                if job_pattern.search(href):
                    seen.add(href)

            log.debug('Scroll %d: %d unique job URLs in DOM', scroll_count, len(seen))

            # no new jobs loaded since last scroll. On slow runners the first
            # scrolls can fire before the page hydrates, so retry a few times
            # (jiggling the scroll position) before concluding it's the end
            if len(seen) == prev_count:
                stalls += 1
                if stalls >= max_stalls:
                    log.info('No new URLs after scroll %d — end of listing reached', scroll_count)
                    break
                log.warning('Scroll %d loaded nothing new (retry %d/%d)',
                            scroll_count, stalls, max_stalls - 1)
                self.driver.execute_script('window.scrollTo(0, 0)')
            else:
                stalls = 0

            new_urls = [u for u in seen if u not in self.scraped_urls]
            if self.limit != -1 and len(new_urls) >= self.limit:
                log.info('Limit of %d new URLs reached after scroll %d', self.limit, scroll_count)
                break

            self._scroll_last_job_into_view()
            scroll_count += 1
            self._wait_for_more_elements('a[href*="/job/"]', element_count)

        result = [u for u in seen if u not in self.scraped_urls]
        log.info('Collected %d new job URLs (%d already scraped, skipped)',
                 len(result), len(seen) - len(result))
        return result

    def scrape_job_page(self, url: str) -> Job:
        """
        Navigate to a job detail page and extract all fields.

        Args:
            url (str): Full URL of the job posting.

        Returns:
            Job: Populated Job object.
        """
        log.info('Scraping job page: %s', url)
        jobObj = Job()
        jobObj.url = url

        self.driver.get(url)
        self._wait_for('h1')

        # job title
        try:
            jobObj.job_title = self.driver.find_element(
                By.CSS_SELECTOR, 'h1').text.strip()
        except NoSuchElementException:
            log.error('Job title (h1) not found: %s', url)

        # company name (.text returns empty for off-screen elements in headless)
        try:
            el = self.driver.find_element(
                By.CSS_SELECTOR, 'h1 + p a[href*="/companies/"]')
            jobObj.company = self.driver.execute_script(
                'return arguments[0].textContent', el).strip()
        except NoSuchElementException:
            log.warning('Company name not found, defaulting to "Unknown": %s', url)
            jobObj.company = 'Unknown'

        # employment type badge (first pill above the title, e.g. "Full-time")
        try:
            el = self.driver.find_element(
                By.CSS_SELECTOR, 'span.rounded-full.uppercase')
            jobObj.employment_type = self.driver.execute_script(
                'return arguments[0].textContent', el).strip()
        except NoSuchElementException:
            log.warning('Employment type badge not found: %s', url)

        # metadata list below the title: location, salary, date posted,
        # closing date (in order)
        meta_items = self.driver.find_elements(
            By.XPATH, '//h1/following::ul[1]/li')
        if len(meta_items) >= 1:
            jobObj.location = meta_items[0].text.strip()
        if len(meta_items) >= 2:
            jobObj.salary = meta_items[1].text.strip()
        if len(meta_items) >= 3:
            raw = meta_items[2].text
            jobObj.date_posted = _parse_date(raw)
            if jobObj.date_posted is None:
                log.warning('Could not parse date_posted %r: %s', raw, url)
        if len(meta_items) >= 4:
            raw = meta_items[3].text
            jobObj.closing_date = _parse_date(raw)
            if jobObj.closing_date is None:
                log.warning('Could not parse closing_date %r: %s', raw, url)
        if len(meta_items) == 0:
            log.warning('Metadata list missing entirely: %s', url)

        # job description body
        try:
            jobObj.job_details = self.driver.find_element(
                By.CSS_SELECTOR, 'div.pasted-prose').text.strip()
        except NoSuchElementException:
            log.warning('Job description not found: %s', url)

        log.debug('Scraped: title=%r company=%r location=%r',
                  jobObj.job_title, jobObj.company, jobObj.location)
        return jobObj

    def close(self) -> None:
        """Quit the browser. Call this when done with the scraper."""
        self.driver.quit()

    def __enter__(self) -> 'JobScraper':
        return self

    def __exit__(self, *_) -> None:
        self.close()

    def scrape(self) -> list[dict]:
        """
        Scroll the listing page to collect all job URLs, then visit each one
        to extract full details.

        Returns:
            list[dict]: New jobs found.
        """
        log.info('Starting scrape (limit=%s)', self.limit if self.limit != -1 else 'none')
        job_urls = self.collect_job_urls()

        if self.limit != -1:
            job_urls = job_urls[:self.limit]

        log.info('Scraping %d job pages', len(job_urls))
        with logging_redirect_tqdm():
            for url in tqdm(job_urls):
                try:
                    jobObj = self.scrape_job_page(url)
                except TimeoutException:
                    # skip (and retry next run) instead of aborting the whole scrape
                    log.error('Timed out loading job page, skipping: %s', url)
                    continue
                self.new_jobs.append(jobObj)
                self.scraped_urls.add(url)

        log.info('Scrape complete: %d jobs collected', len(self.new_jobs))
        return [x.__dict__ for x in self.new_jobs]


if __name__ == '__main__':
    import json
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)-8s %(name)s  %(message)s',
        datefmt='%H:%M:%S',
    )
    max_job_limit = 20
    with JobScraper([], max_job_limit) as job_scraper:
        # test 1: scrape list of job urls on listing page
        # job_url_list = job_scraper.collect_job_urls()
        # print(len(job_url_list), "jobs found")

        # test 2: scrape list of jobs from page
        job_list = job_scraper.scrape()
        print(len(job_list), "jobs found")
        print(json.dumps(job_list, indent=2, default=str, ensure_ascii=False))

        # test 3: scrape details of a single job
        # out = job_scraper.scrape_job_page("https://www.myjob.mu/job/99534/systems-and-network-engineer")
        # print(json.dumps(out.__dict__, indent=2, default=str, ensure_ascii=False))
