import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from 'fs';
import { dirname } from 'path';
import { DateTime } from 'luxon';
import { logger } from '../utils/logging.js';

/** Festive days with an 8am greeting post (only Christmas Day pauses bus service). */
export type HolidayDay = 'Christmas Day' | 'Boxing Day';

const HOLIDAY_ZONE = 'Europe/London';
/** The greeting goes out from this UK hour onwards. */
export const HOLIDAY_POST_HOUR = 8;

export function noServiceDay(now: DateTime): 'Christmas Day' | null {
    const local = now.setZone(HOLIDAY_ZONE);
    return local.month === 12 && local.day === 25 ? 'Christmas Day' : null;
}

export function greetingDay(now: DateTime): HolidayDay | null {
    const local = now.setZone(HOLIDAY_ZONE);
    if (local.month !== 12) return null;
    if (local.day === 25) return 'Christmas Day';
    if (local.day === 26) return 'Boxing Day';
    return null;
}

/** No resumption date: when normal service returns isn't the same every year. */
export function holidayMessage(day: HolidayDay): string {
    return day === 'Christmas Day'
        ? 'Every bus in Bristol is exactly where it should be today. In the depot. Merry Christmas.'
        : 'Holiday timetable today. Fewer buses out, and fewer excuses for the ones that are.';
}

const HOLIDAY_GREETING_PATTERN =
    /\b(?:(?:merry|happy)\s+(?:christmas|xmas|boxing\s+day)|happy\s+holidays|(?:season['’]?s|festive|holiday)\s+greetings)\b/i;

/**
 * On days with a fixed bot holiday post (25-26 December UK time), reject
 * AI-written holiday greetings so the bot does not publish a second one.
 */
export function holidayGreetingIssues(post: string, now: DateTime): string[] {
    if (!DateTime.isDateTime(now) || !now.isValid) return [];
    const day = greetingDay(now);
    if (!day) return [];
    return HOLIDAY_GREETING_PATTERN.test(post)
        ? [`do not include a ${day} or festive greeting; the bot posts its own fixed holiday message separately`]
        : [];
}

export interface HolidayHooks {
    startMonitoring(): void;
    stopMonitoring(): void;
    /** Publish through the normal path (daily cap included); true if it went out. */
    post(message: string, now: DateTime): Promise<boolean>;
}

/**
 * Checked on a timer, not only at startup, so monitoring and periodic posting
 * pause at midnight going into Christmas Day, resume at midnight into Boxing
 * Day, and each greeting posts once per day even across restarts.
 */
export class HolidaySchedule {
    private monitoring: boolean | null = null;
    private posting = false;
    private readonly postedDates = new Set<string>();

    constructor(private readonly statePath: string, private readonly hooks: HolidayHooks) {}

    async tick(now: DateTime = DateTime.now()): Promise<void> {
        const local = now.setZone(HOLIDAY_ZONE);
        const pauseDay = noServiceDay(local);
        if (pauseDay && this.monitoring !== false) {
            logger.info(`🎄 ${pauseDay}: no bus service, monitoring paused`);
            this.hooks.stopMonitoring();
            this.monitoring = false;
        } else if (!pauseDay && this.monitoring !== true) {
            if (this.monitoring === false) logger.info('Bus service day: monitoring resumed');
            this.hooks.startMonitoring();
            this.monitoring = true;
        }
        const day = greetingDay(local);
        const today = local.toISODate();
        if (!day || !today || local.hour < HOLIDAY_POST_HOUR || this.posting || this.postedOn(today)) return;
        this.posting = true;
        try {
            const sent = await this.hooks.post(holidayMessage(day), local);
            if (sent) {
                this.recordPosted(today, day);
                logger.info(`✅ ${day} post sent`);
            } else {
                logger.warn(`${day} post not sent; will try again`);
            }
        } catch (error: any) {
            logger.error(`Failed to post ${day} message`, { error: error.message });
        } finally {
            this.posting = false;
        }
    }

    private postedOn(date: string): boolean {
        return this.postedDates.has(date) || Boolean(this.readState()[date]);
    }

    private readState(): Record<string, string> {
        try {
            if (!existsSync(this.statePath)) return {};
            const value = JSON.parse(readFileSync(this.statePath, 'utf8'));
            return value && typeof value === 'object' && !Array.isArray(value) ? value : {};
        } catch {
            return {};
        }
    }

    private recordPosted(date: string, day: HolidayDay): void {
        this.postedDates.add(date);
        // Keep the last few years only; the file stays tiny.
        const state = Object.fromEntries(
            Object.entries({ ...this.readState(), [date]: day }).sort().slice(-10));
        try {
            mkdirSync(dirname(this.statePath), { recursive: true });
            const temporary = `${this.statePath}.new-${process.pid}`;
            writeFileSync(temporary, `${JSON.stringify(state, null, 2)}\n`, { encoding: 'utf8', mode: 0o600 });
            renameSync(temporary, this.statePath);
        } catch (error: any) {
            logger.warn('Could not record the holiday post', { error: error.message });
        }
    }
}
