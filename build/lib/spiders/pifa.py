import os
from datetime import date

import scrapy
from scrapy.http import FormRequest

import database
from items import SOURCE_MUTUAL, NavpuItem
from pifa_parsing import (
    FACTS_URL,
    as_of_date_from,
    last_weekday,
    parse_pifa_page,
    today_pht,
)


def _as_bool(value) -> bool:
    """Accept True/1/"true"/"yes"/"on" from -a, -s, or the environment."""
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _as_date(value) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError:
        return None


class PifaSpider(scrapy.Spider):
    """Scrape the latest NAVPS for all PIFA mutual funds (one page).

    PIFA's robots.txt has no Crawl-Delay; 10s keeps us polite without
    dragging out future multi-page runs. UITF stays at the project-wide 60s.

    Weekend check: PIFA keeps showing the next business day on Saturday
    and Sunday, but every fund reads "N.S" instead of a NAVPS. On those
    days the default page is ignored and the NAV-history search is asked
    for the latest weekday (Friday) instead. This runs before the
    freshness check, so the Friday values are always fetched.

    Freshness check: on weekdays, the page's "As of MM/DD/YYYY" heading is
    compared to the latest as_of_date stored for source='mutual'. If it has
    not advanced, the run yields nothing - making frequent cron probes
    cheap. If the page has no numeric NAVPS at all (PIFA rolled over to the
    next business day early), the NAV history for today is fetched instead.

    The as-of date is always logged (found, compared, and skipped/kept)
    so runs can be debugged from the Zyte logs.

    Force a run (ignore the freshness check, e.g. same-day corrections or
    a manual re-scrape) with any of:
        scrapy crawl pifa -a force=1
        scrapy crawl pifa -s FORCE_SCRAPE=1
        FORCE_SCRAPE=1 scrapy crawl pifa
    Even when forced, rows without a numeric NAVPS ("n.s", "N/A") are
    dropped by the parser, so a forced weekend run cannot blank the app.

    Use -a run_date=YYYY-MM-DD to simulate a run date (e.g. replay a
    weekend) without waiting for the calendar.
    """

    name = "pifa"
    allowed_domains = ["pifa.com.ph"]
    custom_settings = {
        "DOWNLOAD_DELAY": 10,
        "DOWNLOAD_DELAY_JITTER": 0,
    }

    def __init__(self, force: str = "", run_date: str = "", *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.force = _as_bool(force)
        self.run_date = _as_date(run_date)

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        if not spider.force:
            spider.force = _as_bool(
                crawler.settings.get("FORCE_SCRAPE")
            ) or _as_bool(os.environ.get("FORCE_SCRAPE"))
        return spider

    def _today(self) -> date:
        return self.run_date or today_pht()

    async def start(self):
        yield scrapy.Request(FACTS_URL, callback=self.parse)

    def _history_request(self, target_date: str, retry: int = 0) -> FormRequest:
        """POST the date picker on the facts-figures page for `target_date`."""
        return FormRequest(
            FACTS_URL,
            formdata={"nav_date": target_date},
            callback=self.parse_history,
            cb_kwargs={"target_date": target_date, "retry": retry},
            dont_filter=bool(retry),
        )

    def parse(self, response):
        today = self._today()
        if today.weekday() >= 5:
            target = last_weekday(today).isoformat()
            self.logger.info(
                "weekend run (%s) - fetching latest weekday %s from NAV "
                "history instead of the 'N.S' weekend page",
                today.isoformat(),
                target,
            )
            yield self._history_request(target)
            return

        as_of_date = as_of_date_from(response)
        items = list(parse_pifa_page(response))
        funds = sum(1 for item in items if isinstance(item, NavpuItem))
        if funds == 0:
            # PIFA sometimes rolls over to the next business day before the
            # current day's values are posted. Ask the history for today.
            target = last_weekday(today).isoformat()
            self.logger.info(
                "no numeric NAVPS on %s (as of %s) - retrying NAV history "
                "for %s",
                response.url,
                as_of_date,
                target,
            )
            yield self._history_request(target)
            return

        latest = database.get_latest_as_of_date(SOURCE_MUTUAL)
        self.logger.info(
            "page as-of date: %s (DB as-of date: %s, force=%s)",
            as_of_date,
            latest,
            self.force,
        )
        if not self.force and as_of_date and latest is not None:
            if as_of_date <= latest:
                if database.latest_batch_has_no_navpu(SOURCE_MUTUAL):
                    self.logger.info(
                        "DB as-of %s has no NAVPS (legacy weekend batch) - "
                        "re-scraping to repair",
                        latest,
                    )
                else:
                    self.logger.info(
                        "up to date: source as-of %s <= DB %s - skipping %s",
                        as_of_date,
                        latest,
                        response.url,
                    )
                    return
        self.logger.info(
            "parsed %d funds from %s (as of %s)", funds, response.url, as_of_date
        )
        yield from items

    def parse_history(self, response, target_date, retry=0):
        as_of_date = as_of_date_from(response)
        items = list(parse_pifa_page(response))
        funds = sum(1 for item in items if isinstance(item, NavpuItem))

        # PIFA occasionally answers the POST with an unprocessed page
        # (as-of 01/01/1970, all "N.S"). Retry once when the response date
        # does not match the date we asked for.
        if funds == 0 and as_of_date != target_date and retry < 1:
            self.logger.warning(
                "NAV history %s returned as-of %s - retrying once",
                target_date,
                as_of_date,
            )
            yield self._history_request(target_date, retry=retry + 1)
            return

        self.logger.info(
            "NAV history %s: parsed %d funds (page as-of %s)",
            target_date,
            funds,
            as_of_date,
        )
        if funds == 0:
            self.logger.warning(
                "NAV history for %s returned no numeric NAVPS - database "
                "left unchanged",
                target_date,
            )
            return
        yield from items
