import asyncio

from aiohttp import web
from loguru import logger

from pf_bot.categories import load_catalog
from pf_bot.dialog import build_bot
from pf_bot.pf_client import PlanfixClient
from pf_bot.pf_webhook import create_app
from pf_bot.poller import PlanfixPoller
from pf_bot.settings import load_settings
from pf_bot.store import Store
from pf_bot.tm_client import TelemostClient


async def main() -> None:
    settings = load_settings()
    catalog = load_catalog(settings.categories_file)
    store = Store(settings.database)
    pf = PlanfixClient(settings.planfix_base_url, settings.planfix_token)
    tm = TelemostClient(settings.yandex_bot_token)
    bot = build_bot(settings, catalog, store, pf, tm)
    poller = PlanfixPoller(store, pf, tm, closed_status_ids=catalog.closed_status_ids)

    # кэш сотрудников грузится в фоне: недоступность Planfix на старте
    # не должна блокировать webhook и polling
    first_load = asyncio.create_task(pf.load_users())

    app = create_app(store, tm, pf)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, settings.web_host, settings.web_port)
    await site.start()
    logger.info("Webhook-приёмник Planfix: http://{}:{}/pf/event", settings.web_host, settings.web_port)

    poller_task = asyncio.create_task(poller.run())
    users_task = asyncio.create_task(pf.users_refresher())
    try:
        await bot.run()
    finally:
        poller.stop()
        first_load.cancel()
        users_task.cancel()
        await poller_task
        await runner.cleanup()
        await pf.close()
        await tm.close()


if __name__ == "__main__":
    asyncio.run(main())
