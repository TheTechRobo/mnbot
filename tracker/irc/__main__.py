import os
import asyncio

import aiohttp
import datetime
import validators
import traceback

import sqlalchemy

from bot2h import Bot, Colour, Format, User

from ..common import db, model

H2IBOT_GET_URL = os.environ['H2IBOT_GET_URL']
H2IBOT_POST_URL = os.environ['H2IBOT_POST_URL']
TRACKER_BASE_URL = os.environ['TRACKER_BASE_URL'].rstrip("/")
DOCUMENTATION_URL = os.environ['DOCUMENTATION_URL']
MNBOT_HEADER = "//! mnbot v1" # DO NOT ADD \n or \r\n here.

def is_mnbot_js(payload):
    """
    Returns true if the payload is a mnbot CJS header.
    """
    if not payload.startswith(MNBOT_HEADER): return False
    def validate_suffix(payload, suffix):
        return payload[len(MNBOT_HEADER):len(MNBOT_HEADER)+len(suffix)] == suffix
    return validate_suffix(payload, "\n") or validate_suffix(payload, "\r\n")

def item_url(id):
    if not id:
        return "<N/A>"
    return f"{TRACKER_BASE_URL}/job/{id}"

bot = Bot(H2IBOT_GET_URL, H2IBOT_POST_URL, max_coros = 1)

PRESET_USER_AGENTS = {
    "curl": "curl/7.88.1",
    "archivebot": (
        "ArchiveTeam ArchiveBot/20240923.203d40a (wpull 2.0.3) and not Mozilla/5.0 "
        "(Windows NT 6.1; WOW64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/42.0.2311.90 Safari/537.36"
    ),
    "googlebot1": (
        "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
    ),
}
DYNAMIC_USER_AGENTS = ("default", "stealth", "minimal", "googlebot")

class ValidationError(Exception):
    def __init__(self, url):
        self.url = url

class CustomMessageException(Exception):
    def __init__(self, msg):
        self.msg = msg

def select_ua(ua):
    if ua.startswith("$"):
        return ua
    elif user_agent := PRESET_USER_AGENTS.get(ua):
        return "$" + user_agent
    elif ua in DYNAMIC_USER_AGENTS:
        return ua
    else:
        raise CustomMessageException(f"Invalid user agent selection! Please select one of the presets ({list(PRESET_USER_AGENTS) + list(DYNAMIC_USER_AGENTS)}) or prefix the user agent with $ for a freeform input.")

async def fetch_custom_js(url):
    try:
        async with AIOHTTP_SESSION.get(url) as resp:
            if resp.status != 200:
                raise CustomMessageException(f"Failed to retrieve custom JS! Got status {resp.status} (expected 200).")
            custom_js = await resp.text()
            if not is_mnbot_js(custom_js):
                raise CustomMessageException("Error: Custom JS must start with a valid mnbot header.")
            return custom_js
    except Exception as e:
        print("Custom JS exception:")
        traceback.print_exc()
        raise CustomMessageException(f"Failed to retrieve custom JS ({type(e)} was raised).")

def validate_depth(depth):
    try:
        if depth in ("inf", "infinity"):
            return None
        else:
            depth = int(depth)
            if depth < 0:
                raise ValueError
            return depth
    except (ValueError, AssertionError):
        raise CustomMessageException("Invalid depth value! Please supply either an integer >= 0 or 'inf' for no limit.")

@bot.add_argument("--delay", type = int, default = None)
@bot.add_argument("--for", "--cc", dest = "cc", action = "append")
@bot.add_argument("--tag", default = None)
@bot.add_argument("--accept", default = None)
@bot.add_argument("--depth", default = "0")
@bot.add_argument("--concurrency", "-c", type = int, default = 1)
@bot.add_argument(
    "--user-agent", "-u",
    metavar = "{" + ",".join(list(DYNAMIC_USER_AGENTS) + list(PRESET_USER_AGENTS.keys())) + ",$...}",
    default = "default"
)
@bot.add_argument("--explanation", "--explain", "-e")
@bot.add_argument("--custom-js")
@bot.add_argument("--skip-url-validation", action = "store_true")
@bot.add_argument("--nice", "-n", type = int, default = None)
@bot.add_argument("url")
@bot.add_argument("redirector", nargs = "?", metavar = "<")
@bot.argparse("!brozzle")
@bot.command({"!b", "!brozzle"}, required_modes="+@")
async def brozzle(self: Bot, user: User, ran, args):
    depth = validate_depth(args.depth)
    metadata = {}
    is_bulk = (args.redirector == "<")
    if args.nice is None:
        args.nice = 10 if is_bulk else 0
    elif args.nice < -10:
        if "@" not in user.modes:
            yield "Sorry, but only operators can queue with a niceness lower than -10."
            return
    if args.skip_url_validation:
        if "@" not in user.modes:
            yield "Sorry, but only operators can bypass URL validation."
            return

    cjs_config = None
    if args.custom_js:
        if "@" not in user.modes:
            yield "Sorry, but only operators can include custom JavaScript."
            return
        cjs_config = await fetch_custom_js(args.custom_js)
    ua_config = select_ua(args.user_agent)

    initial_ruleset = db.JobRuleset(
            db.generate_id(),
            ua = db.RulesetColumn(ua_config, []),
            custom_js = db.RulesetColumn(cjs_config, []),
            skip = db.RulesetColumn(False, []),
            accept = db.RulesetColumn(False, []),
    )
    if args.accept is not None:
        db.regex.compile(args.accept)
        initial_ruleset.accept.rules.append(db.JobRule(args.accept, True))

    created_by = user.nick
    if args.cc:
        created_by += ", " + ", ".join(args.cc)

    job_id = db.generate_id()
    job = db.JobCreation(
        job_id = job_id,
        created_by = created_by,
        metadata = metadata,
        initial_page = args.url,
        concurrency = args.concurrency,
        nice = args.nice,
        note = args.explanation,
        initial_ruleset = initial_ruleset,
        depth = depth,
        tag = args.tag,
        delay = args.delay,
    )

    async with ENGINE.connect() as conn:
        queue = db.Connection(conn)
        await queue.create_jobs([job])

        num_urls = 0
        async def submit_page_batch(pages):
            nonlocal num_urls
            data = []
            for page in pages:
                if not args.skip_url_validation:
                    result = validators.url(page, strict_query = False, private = False)
                    if result is not True:
                        raise ValidationError(page)
                data.append(db.PageCreation(page_id = db.generate_id(), payload = page, parent_page = None))
            res = await queue.create_pages(job_id, data)
            # create_pages returns a mapping of {given_id: actual_id}.
            # If given_id != actual_id, the page was already in the database.
            # (In this case, that means there was duplication in the list.)
            num_urls += sum(1 for key, value in res.items() if key == value)

        if is_bulk:
            try:
                async with AIOHTTP_SESSION.get(args.url) as resp:
                    if resp.status != 200:
                        yield f"Failed to retrieve URL list! Got status {resp.status} (expected 200)."
                        return
                    buf = []
                    async for url in resp.content:
                        url = url.decode().rstrip("\r\n")
                        if not url:
                            continue
                        buf.append(url)
                        if len(buf) >= 50:
                            await submit_page_batch(buf)
                            buf = []
                    if buf:
                        await submit_page_batch(buf)
                        buf = []
            except ValidationError as e:
                raise
            except Exception as e:
                yield f"Failed to retrieve the URL list ({type(e)} was raised)."
                print("Retrieval exception:")
                traceback.print_exc()
                return
            if num_urls == 0:
                yield "Your list appears to be empty."
                return
            await conn.commit()
            yield f"Queued {num_urls} pages from {args.url} for Brozzler-based archival. You will be notified when it finishes. Use !status {job_id} or check {item_url(job_id)} for details."
        else:
            if args.redirector:
                yield "Sorry, but only one URL or URL list can be specified at a time."
                return
            await submit_page_batch([args.url])
            await conn.commit()
            yield f"Queued {args.url} for Brozzler-based archival. You will be notified when it finishes. Use !status {job_id} or check {item_url(job_id)} for details."

@bot.add_argument("--default", action = "store_true", default = False)
@bot.add_argument("--add-before", default = None, type = int)
@bot.add_argument("--ensure-ruleset", default = None)
@bot.add_argument("arg")
@bot.add_argument("pattern", nargs = "?")
@bot.add_argument("setting", choices = ("ua", "user_agent", "custom_js", "skip", "accept"))
@bot.add_argument("job_id")
@bot.argparse("!addrule")
@bot.command(("!addrule", "!ar"), required_modes = "+@")
async def addrule(self: Bot, user: User, ran, args):
    if args.default and args.add_before:
        raise CustomMessageException("Sorry, but --default can't be used with --add-before.")
    if (args.default and args.pattern) or (not args.default and not args.pattern):
        raise CustomMessageException("One of --default or PATTERN must be specified, but not both.")
    if args.pattern:
        # Ensure the regex can be compiled
        db.regex.compile(args.pattern)

    async with ENGINE.begin() as conn:
        queue = db.Connection(conn)
        if args.setting in ("skip", "accept"):
            key = args.setting
            val = args.arg.lower()
            if val not in ("true", "false"):
                raise CustomMessageException("Sorry, but that is not a valid value. Please select between true and false.")
            payload = (val == "true")
        elif args.setting in ("ua", "user_agent"):
            key = "ua"
            payload = select_ua(args.arg)
        elif args.setting == "custom_js":
            if "@" not in user.modes:
                raise CustomMessageException("Sorry, but only operators can include custom JavaScript.")
            key = "custom_js"
            payload = await fetch_custom_js(args.arg)
        else:
            raise RuntimeError("Unreachable code")
        ruleset = await queue.get_job_ruleset(args.job_id, for_update = True)
        if args.default:
            getattr(ruleset, key).default = payload
            nid = await queue.new_ruleset(args.job_id, ruleset, args.ensure_ruleset)
            yield f"Set default {key} rule (new ruleset ID: {nid})."
            return
        idx = getattr(ruleset, key).add(db.JobRule(args.pattern, payload), args.add_before)
        nid = await queue.new_ruleset(args.job_id, ruleset, args.ensure_ruleset)
    yield f"Created new {key} rule at index {idx} (new ruleset ID: {nid})."

@bot.command(("!ignore", "!ig"), required_modes = "+@")
async def ignore(self: Bot, user: User, ran, job_id, pattern):
    db.regex.compile(pattern)
    job_id = db.parse_id(job_id)
    async with ENGINE.begin() as conn:
        queue = db.Connection(conn)
        ruleset = await queue.get_job_ruleset(job_id, for_update = True)
        accept_idx = ruleset.accept.add(db.JobRule(pattern, False))
        skip_idx = ruleset.skip.add(db.JobRule(pattern, True))
        id = await queue.new_ruleset(job_id, ruleset)
        yield f"Created new ruleset {id} (accept index: {accept_idx}, skip index: {skip_idx})"

@bot.add_argument("--index", action = "store_true")
@bot.add_argument("--ensure-ruleset", default = None)
@bot.add_argument("pattern_or_index")
@bot.add_argument("setting", nargs = "?", default = "all")
@bot.add_argument("job_id")
@bot.argparse("!delrule")
@bot.command(("!delrule", "!dr"), required_modes = "+@")
async def delrule(self: Bot, user: User, ran, args):
    key = args.setting
    if key in ("reject", "no_skip"):
        yield f"Please use 'accept' or 'skip' when removing rules rather than 'reject' or 'no_skip'."
        return
    if key == "user_agent":
        key = "ua"
    if key not in db.JobRuleset.all_columns:
        if key == "all":
            if args.index:
                yield f"Sorry, but you have to specify a setting when removing a rule by its index."
                return
        else:
            yield f"Sorry, but '{key}' is not a valid rule type (choose from {db.JobRuleset.all_columns})."
            return
    async with ENGINE.begin() as conn:
        queue = db.Connection(conn)
        ruleset = await queue.get_job_ruleset(args.job_id)
        if args.index:
            old_rule = getattr(ruleset, key).remove(int(args.pattern_or_index))
            message = f"Removed {key} rule {old_rule} (new ruleset ID: %s)."
        else:
            if key == "all":
                num_removed = ruleset.remove_all_by_scope(args.pattern_or_index)
            else:
                num_removed = getattr(ruleset, key).remove_by_scope(args.pattern_or_index)
            if num_removed == 0:
                raise CustomMessageException("No rule with that pattern was found.")
            s = "" if num_removed == 1 else "s"
            message = f"Removed {num_removed} rule{s} (new ruleset ID: %s)."
        nid = await queue.new_ruleset(args.job_id, ruleset, args.ensure_ruleset)
    yield message % nid

@bot.command({"!concurrency", "!con"}, required_modes = "+@")
async def concurrency(self: Bot, user: User, ran, job_id, num):
    job_id = db.parse_id(job_id)
    try:
        num = int(num)
        assert num >= 0
    except (ValueError, AssertionError):
        yield "Sorry, but concurrency must be a positive integer."
        return
    async with ENGINE.begin() as conn:
        q = sqlalchemy.update(model.jobs).where(model.jobs.c.job_id == job_id).values(concurrency = num)
        res = await conn.execute(q)
        assert res.rowcount == 1
    yield f"Updated concurrency of {job_id} to {num}."

@bot.command({"!delay", "!d"}, required_modes = "+@")
async def delay(self: Bot, user: User, ran, job_id, new_delay = None):
    job_id = db.parse_id(job_id)
    if new_delay:
        try:
            new_delay = int(new_delay)
            assert new_delay >= 0
            if new_delay == 0:
                new_delay = None
        except (ValueError, AssertionError):
            yield "Sorry, but delay must be a positive integer."
            return
        async with ENGINE.begin() as conn:
            q = sqlalchemy.update(model.jobs).where(model.jobs.c.job_id == job_id).values(delay = new_delay, not_claimable_before = None)
            res = await conn.execute(q)
        if res.rowcount == 0:
            raise CustomMessageException("No job with that ID was found.")
        assert res.rowcount == 1
        if new_delay is None:
            yield f"Successfully removed the delay from {job_id}."
        else:
            yield f"Successfully changed the delay for job {job_id} to {new_delay} seconds."
    else:
        async with ENGINE.connect() as conn:
            conn = await conn.execution_options(postgresql_readonly = True)
            q = sqlalchemy.select(model.jobs.c.delay, model.jobs.c.not_claimable_before).where(model.jobs.c.job_id == job_id)
            res = await conn.execute(q)
            if row := res.one_or_none():
                if row.delay:
                    message = f"Job {job_id} has a delay of {row.delay} seconds"
                    if row.not_claimable_before:
                        message += f" and won't be claimed before {row.not_claimable_before.replace(microsecond = 0)}"
                    message += "."
                else:
                    message = f"Job {job_id} has no delay."
                yield message
            else:
                yield "No job with that ID was found."

async def generate_status_message(job: str, queue: db.Connection):
    q = sqlalchemy.select(model.jobs.c.status, model.jobs.c.initial_page, model.jobs.c.note).where(model.jobs.c.job_id == job)
    ts = db.parse_id_ex(job).timestamp / 1000
    date = datetime.datetime.fromtimestamp(ts, datetime.UTC)
    res = await queue.conn.execute(q)
    ent = res.one_or_none()
    if not ent:
        return f"No job with ID {repr(job)} could be found."
    return f"Job {job} ({repr(ent[1])}) has status {ent[0].name} and was queued at {date.isoformat(timespec='seconds')}. See {item_url(job)} for more information. Explanation: {ent[2]}"

async def health_check(queue: db.Connection):
    status = await queue.get_pipeline_health_status()
    match status:
        case db.PipelineHealthStatus.HEALTHY:
            health = "All pipelines report being healthy."
        case db.PipelineHealthStatus.DEGRADED:
            health = "Some pipelines report being unhealthy."
        case db.PipelineHealthStatus.UNHEALTHY:
            health = "All pipelines are unhealthy!"
    return f"{health} See {TRACKER_BASE_URL}/pipelines for more information."

@bot.command("!status")
async def status(self: Bot, user: User, ran, *jobs):
    async with ENGINE.connect() as conn:
        conn = await conn.execution_options(postgresql_readonly = True)
        queue = db.Connection(conn)
        if jobs:
            for job in jobs:
                yield await generate_status_message(job, queue)
        else:
            yield await health_check(queue)
            count = await queue.get_job_counts()
            if not count:
                yield "There aren't any queued or running jobs."
            else:
                yield f"There are currently {count} active jobs."

@bot.command("!df")
async def df(self: Bot, user: User, ran):
    async with ENGINE.connect() as conn:
        conn = await conn.execution_options(postgresql_readonly = True)
        yield await health_check(db.Connection(conn))

@bot.command({"!explain", "!e"}, required_modes = "+@")
async def explain(self: Bot, user: User, ran, id, *reason):
    id = db.parse_id(id)
    async with ENGINE.begin() as conn:
        r = " ".join(reason) or None
        q = sqlalchemy.update(model.jobs).where(model.jobs.c.job_id == id).values(note = r)
        res = await conn.execute(q)
        if res.rowcount:
            yield f"Reason for {id} set to {r!r}."
        else:
            yield "No item was found."

@bot.command("!depth", required_modes = "+@")
async def depth(self: Bot, user: User, ran, job_id, newval):
    depth = validate_depth(newval)
    job_id = db.parse_id(job_id)
    async with ENGINE.begin() as conn:
        queue = db.Connection(conn)
        r = await conn.execute(sqlalchemy.update(model.jobs).where(model.jobs.c.job_id == job_id).values(depth = depth))
        assert r.rowcount == 1
        new_status = await queue.update_job_status(job_id, allow_resumption = False)
        if new_status == model.JobStatus.ABORTED:
            yield f"Successfully updated job depth. The job was aborted and won't be resumed automatically."
        else:
            yield f"Successfully updated job depth. Recalculated status: {new_status.name}"

@bot.command("!nice", required_modes = "+@")
async def setnice(self: Bot, user: User, ran, job_id, newval):
    try:
        nice = int(newval)
    except ValueError:
        raise CustomMessageException("Invalid nice value!")
    if nice < -10 and "@" not in user.modes:
        raise CustomMessageException("Sorry, but only operators can queue with a niceness below -10.")

    job_id = db.parse_id(job_id)
    async with ENGINE.begin() as conn:
        r = await conn.execute(sqlalchemy.update(model.jobs).where(model.jobs.c.job_id == job_id).values(nice = nice))
        if r.rowcount == 0:
            raise CustomMessageException(f"Job {job_id} not found.")
        assert r.rowcount == 1
    yield f"Successfully updated the niceness of job {job_id} to {nice}."

@bot.command("!abort", required_modes = "+@")
async def abort(self: Bot, user: User, ran, job_id):
    job_id = db.parse_id(job_id)
    async with ENGINE.begin() as conn:
        queue = db.Connection(conn)
        await queue.abort_job(job_id)
        yield f"Job {job_id} has been aborted."

# Hack - need to do a better API for this
@bot.command("!untag")
async def untag(self: Bot, user: User, ran, job_id):
    async with ENGINE.connect() as conn:
        job_id = db.parse_id(job_id)
        q = sqlalchemy.update(model.jobs).where(model.jobs.c.job_id == job_id).values(tag = None)
        res = await conn.execute(q)
        if res.rowcount == 0:
            yield f"Job {job_id} does not exist."
            return
        assert res.rowcount == 1
        await conn.commit()
        yield f"Successfully changed tag of {job_id} to None."

@bot.command("!tag")
async def tag(self: Bot, user: User, ran, command: str, pipeline_id: str, tag = None):
    async with ENGINE.connect() as conn:
        if command == "list":
            if tag:
                yield "Too many arguments for !tag list."
                return
            conn = await conn.execution_options(postgresql_readonly = True)
            queue = db.Connection(conn)
            try:
                pipeline = await queue.pipeline(pipeline_id)
            except db.NoSuchPipelineError:
                yield f"Pipeline {pipeline_id} does not exist."
                return
            tags = await pipeline.get_tags()
            if tags:
                message = f"Pipeline {pipeline_id} has the following tags: "
                message += ", ".join(tags)
            else:
                message = f"Pipeline {pipeline_id} has no tags."
            yield message
        elif not tag:
            if command in ("add", "remove"):
                yield "A tag must be provided."
                return
            job_id, tag = db.parse_id(command), pipeline_id
            q = sqlalchemy.update(model.jobs).where(model.jobs.c.job_id == job_id).values(tag = tag)
            res = await conn.execute(q)
            if res.rowcount == 0:
                yield f"Job {job_id} does not exist."
                return
            assert res.rowcount == 1
            await conn.commit()
            yield f"Successfully changed tag of {job_id} to {tag}."
            return
        else:
            if "@" not in user.modes:
                yield "Sorry, but only operators can modify tags."
                return
            queue = db.Connection(conn)
            try:
                pipeline = await queue.pipeline(pipeline_id)
            except db.NoSuchPipelineError:
                yield f"Pipeline {pipeline_id} does not exist."
                return
            if command == "add":
                await pipeline.create_tags(tag)
                await conn.commit()
                yield f"Added {tag} to pipeline {pipeline_id}."
            elif command == "remove":
                res = await pipeline.remove_tags(tag)
                await conn.commit()
                if res:
                    yield f"Removed {tag} from pipeline {pipeline_id}."
                else:
                    yield f"Tag {tag} was not found on pipeline {pipeline_id}, no action was taken."
            else:
                yield "Invalid subcommand."

@bot.command("!help")
async def help(self: Bot, user: User, ran, command = None):
    yield f"Documentation can be found at {DOCUMENTATION_URL}."

@bot.command("!page")
async def page(self: Bot, user: User, ran, page_id, action, arg = None):
    page_id = db.parse_id(page_id)
    async with ENGINE.connect() as conn:
        queue = db.Connection(conn)
        if arg:
            if "+" not in user.modes and "@" not in user.modes:
                yield "Sorry, but only voiced users can update page metadata."
                return
            if action == "status":
                arg = arg.upper()
                if arg == "TODO":
                    arg = "READY"
                elif arg in ("DONE", "COMPLETED"):
                    q = sqlalchemy.update(model.pages).where(model.pages.c.page_id == page_id).values(status = model.PageStatus.READY, attempts_remaining = 0).returning(model.pages.c.job_id)
                    res = await conn.execute(q)
                    job_id = res.scalar_one_or_none()
                    if not job_id:
                        raise CustomMessageException(f"Could not find any page by the ID '{page_id}'.")
                    yield f"Updated page {page_id} to status READY and attempts_remaining 0."
                    await queue.update_job_status(job_id)
                    await conn.commit()
                    return
                try:
                    ns = model.PageStatus[arg]
                except KeyError:
                    raise CustomMessageException("Unknown enum value!")
                q = sqlalchemy.update(model.pages).where(model.pages.c.page_id == page_id).returning(sqlalchemy.text("OLD.status"), model.pages.c.job_id).values(status = ns)
                res = await conn.execute(q)
                row = res.one_or_none()
                if row is None:
                    raise CustomMessageException(f"Could not find any page by the ID '{page_id}'.")
                await queue.update_job_status(row[1])
                await conn.commit()
                if ns.name == model.PageStatus[row[0]].name:
                    message = f"Page {page_id} already has the status {ns.name}."
                else:
                    message = f"Updated {page_id} to status {ns.name}."
                if ns.name == "READY":
                    message += f" To set a new attempts_remaining value, use !page {page_id} tries VALUE."
                yield message
            elif action == "tries":
                try:
                    nt = int(arg)
                except ValueError:
                    yield f"Invalid integer {arg}."
                    return
                await queue.retry_page(page_id, nt)
                await conn.commit()
                yield f"Cleared attempt counter and set maximum of {nt} tries for {page_id}."
                return
            else:
                yield f"{action} is not a valid query."
                return
        else:
            conn = await conn.execution_options(postgres_readonly = True)
            if action == "status":
                q = sqlalchemy.select(model.pages.c.status).where(model.pages.c.page_id == page_id)
                res = await conn.scalar(q)
                if not res:
                    yield f"Page {page_id} does not exist."
                    return
                yield f"Page {page_id} has status {res.name}."
                return
            elif action == "tries":
                q = sqlalchemy.select(model.pages.c.attempts, model.pages.c.attempts_remaining).where(model.pages.c.page_id == page_id)
                result = await conn.execute(q)
                res = result.first()
                if not res:
                    yield f"Page {page_id} does not exist."
                    return
                yield f"Since last reset, page {page_id} has been tried {res[0]} out of {res[0] + res[1]} allowed attempts."
                return
            else:
                yield f"{action} is not a valid query."
                return

RED = Colour.make_colour(Colour.RED)
@bot.exception_handler
async def handler(self: Bot, command, user: User, e):
    if isinstance(e, db.InvalidIdError):
        return f"{user.nick}: {RED}Invalid UUID."
    elif isinstance(e, ValidationError):
        return f"{user.nick}: {RED}Failed to validate URL {repr(e.url)}, cowardly bailing out.{Format.RESET} (Ops may use --skip-url-validation to bypass this.)"
    elif isinstance(e, db.SerializationFailure):
        return f"{user.nick}: {RED}Serialization failure! Please try again."
    elif isinstance(e, CustomMessageException):
        return f"{user.nick}: {e.msg}"
    elif isinstance(e, db.regex.error):
        return f"{user.nick}: Regex compilation error! Note: mnbot uses the Python 'regex' module."
    else:
        print("Exception occurred!")
        traceback.print_exc()
        return f"{user.nick}: {RED}An error occurred while processing the command."

async def main():
    global ENGINE, AIOHTTP_SESSION
    ENGINE = await db.create_engine()
    AIOHTTP_SESSION = aiohttp.ClientSession()
    print("Connected to database, starting IRC bot...", flush = True)
    await bot.run_forever()

if __name__ == "__main__":
    asyncio.run(main())

