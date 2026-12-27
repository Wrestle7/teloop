import asyncio
import logging

import pytest

from digest import freeze, stats
from phase_log import Journal


def capture():
    logger = logging.Logger("runner", logging.DEBUG)
    journal = Journal()
    logger.addHandler(journal)
    return logger, journal


def test_threshold_restoration_and_failure():
    logger, journal = capture()
    logger.error("outside")
    with journal.phase("main", 30):
        with pytest.raises(LookupError):
            with journal.phase("child"):
                logger.info("filtered")
                with journal.phase("detail", 10):
                    logger.debug("one")
                logger.warning("two")
                raise LookupError("exit")
        logger.info("filtered")
        logger.error("three")
    assert freeze(journal) == (
        ("detail", 10, "one"), ("child", 30, "two"), ("main", 40, "three")
    )
    with pytest.raises(RuntimeError):
        journal.clear()
    with pytest.raises(RuntimeError):
        _ = journal.records


def test_async_interleaving_and_context_inheritance():
    logger, journal = capture()

    async def job(name):
        logger.info("inherited and filtered")
        logger.warning("inherited %s", name)
        with journal.phase(name, 10):
            await asyncio.sleep(0)
            logger.debug("task %s", name)

    async def run():
        with journal.phase("parent", 30):
            await asyncio.gather(job("A"), job("B"))
            logger.warning("done")

    asyncio.run(run())
    assert [record.getMessage() for record in journal.get_records("A")] == ["task A"]
    assert [record.getMessage() for record in journal.get_records("B")] == ["task B"]
    parent = [record.getMessage() for record in journal.get_records("parent")]
    assert parent[-1] == "done"
    assert sorted(parent[:-1]) == ["inherited A", "inherited B"]
    assert len(journal.history()) == 5


def test_repeated_record_identity_and_clear_order():
    logger, journal = capture()
    with journal.phase("alpha"):
        logger.info("old")
        same = journal.records[0]
        with journal.phase("z"):
            logger.handle(same)
            logger.handle(same)
        saved = freeze(journal)
    with journal.phase("alpha"):
        journal.clear()
        logger.error("a%s", "1")
        logger.error("z")
        logger.info("a1")
    assert saved == (("alpha", 20, "old"), ("z", 20, "old"), ("z", 20, "old"))
    assert journal.history()[:2] == (("z", same), ("z", same))
    assert journal.history()[0][1] is same
    assert freeze(journal) == (
        ("z", 20, "old"), ("z", 20, "old"), ("alpha", 40, "a1"),
        ("alpha", 40, "z"), ("alpha", 20, "a1"),
    )
    report = stats(journal)
    assert report == (("z", 2, 1, 20, "old"), ("alpha", 3, 2, 40, "a1"))
    assert all(type(n) is int for row in report for n in row[1:4])


def test_reject_invalid_nesting_without_state_corruption():
    logger, journal = capture()
    with journal.phase("a"):
        with journal.phase("b"):
            for name, level in [("a", 1), ("b", 0), ("", 10), (1, 1), ("c", True), ("c", -1)]:
                with pytest.raises(ValueError):
                    with journal.phase(name, level):
                        logger.error("invalid")
            logger.info("still in b")
            journal.clear()
            assert stats(journal) == ()
        logger.warning("alive")
    assert freeze(journal) == (("a", 30, "alive"),)
