import logging

from digest import freeze, stats
from phase_log import Journal


def test_live_phase():
    journal = Journal()
    logger = logging.Logger("capture", logging.DEBUG)
    logger.addHandler(journal)
    original = journal.get_records("call")
    with journal.phase("call"):
        logger.warning("first")
        assert journal.records is original
        journal.clear()
        assert original == []
        logger.error("next")
        assert journal.records is original
    assert [record.getMessage() for record in original] == ["next"]


def test_report():
    journal = Journal()
    logger = logging.Logger("report", logging.DEBUG)
    logger.addHandler(journal)
    with journal.phase("run", logging.INFO):
        logger.debug("noise")
        logger.info("start")
        logger.warning("retry")
    assert freeze(journal) == (("run", 20, "start"), ("run", 30, "retry"))
    assert stats(journal) == (("run", 2, 2, 30, "retry"),)
