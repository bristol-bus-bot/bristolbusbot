import assert from 'node:assert/strict';
import test from 'node:test';

import { botSaidSvg, busWeekSvg, manifest, quoteLayout, validatePack, weeklyDaysSvg, weeklyDistributionSvg, weeklyOperatorsSvg, weeklyPowertrainSvg, weeklyTargetSvg, wrapWords, xml } from '../generate-pack.mjs';

const pack = {
  botSaid: { postText: 'A bus & its timetable <disagree>.', postUrl: 'https://bsky.app/x', route: '75', stop: 'Centre', observedAt: '2026-07-28T12:00:00Z', delayMinutes: 5, operatorRef: 'FBRI', operatorName: 'First Bristol' },
  busWeek: {
    operatorCode: 'FBRI', operatorName: 'First Bristol',
    operatorComparison: [
      { operatorCode: 'FBRI', operatorName: 'First Bristol', readings: 1200, onTime: 809, onTimePct: 67.4 },
      { operatorCode: 'SCGL', operatorName: 'Stagecoach West', readings: 600, onTime: 420, onTimePct: 70.0 },
    ],
    startDate: '2026-07-20', endDate: '2026-07-26',
    onTimePct: 67.4, onTimeReadings: 809, readings: 1200,
    qualification: {status:'indicative',journeys:1000,service_days:7,range_pct:[62,72]},
    targetPct: 87, targetLabel: 'WECA 2026-27 area target', targetGapPoints: 19.6,
    targetFinancialYear: '2026-27',
    targetSource: 'West of England Enhanced Partnership Scheme V7.02 (July 2025), Appendix 5, Table 9',
    targetSourceShort: 'EP Scheme V7.02, Appendix 5, Table 9',
    targetSourceUrl: 'https://example.test/ep-scheme.pdf',
    targetStartsOn: '2026-04-01', targetEndsOn: '2027-03-31',
    longTermTargetPct: 95, longTermTargetLabel: 'WECA 2030 goal',
    longTermTargetGapPoints: 27.6,
    powertrain: {
      identifiedReadings: 1175, unidentifiedReadings: 25,
      electric: { readings: 470, onTime: 300, sharePct: 40, onTimePct: 63.8 },
      dieselOther: { readings: 705, onTime: 490, sharePct: 60, onTimePct: 69.5 },
      onTimeDifferencePoints: -5.7,
    },
    serviceDays: 7, daily: [61, 62, 63, 64, 65, 66, 67],
    distribution: {
      binEdgesSeconds: [-600, -300, -180, -120, -60, 0, 60, 120, 180, 240, 300, 360, 480, 600, 900, 1200],
      counts: [5, 10, 15, 20, 30, 100, 120, 140, 150, 149, 30, 120, 200, 50, 30, 20, 11],
      medianDelaySeconds: 120, p10DelaySeconds: -120, p90DelaySeconds: 480,
    },
  },
};

test('XML and wrapping keep untrusted public text inside the SVG', () => {
  assert.equal(xml('A&B<'), 'A&amp;B&lt;');
  assert.deepEqual(wrapWords('one two three four', 7), ['one two', 'three', 'four']);
  const svg = botSaidSvg(pack.botSaid);
  assert.match(svg, /A bus &amp; its/);
  assert.doesNotMatch(svg, /<disagree>/);
  assert.match(svg, /fill="#0d0f11"/);
  assert.match(svg, /FIRST BRISTOL · LIVE DATA/);
  assert.match(svg, /CURRENT OBSERVATION/);
});

test('both cards use the required Instagram portrait dimensions', () => {
  assert.match(botSaidSvg(pack.botSaid), /width="1080" height="1350"/);
  assert.match(busWeekSvg(pack.busWeek), /width="1080" height="1350"/);
  assert.match(weeklyTargetSvg(pack.busWeek), /width="1080" height="1350"/);
  assert.match(weeklyDaysSvg(pack.busWeek), /width="1080" height="1350"/);
  assert.match(weeklyDistributionSvg(pack.busWeek), /width="1080" height="1350"/);
  assert.match(weeklyPowertrainSvg(pack.busWeek), /width="1080" height="1350"/);
  assert.match(weeklyOperatorsSvg(pack.busWeek), /width="1080" height="1350"/);
});

test('weekly card gates and manifest preserve facts', () => {
  validatePack(pack);
  assert.throws(() => validatePack({ ...pack, busWeek: { ...pack.busWeek, qualification: {status:'unavailable'} } }), /qualification/);
  assert.throws(() => validatePack({
    ...pack,
    busWeek: { ...pack.busWeek, onTimeReadings: 808 },
  }), /match onTimeReadings/);
  const output = manifest(pack, {
    botSaid: 'one.jpg', weeklyHeadline: 'two.jpg',
    weeklyTarget: 'three.jpg', weeklyDays: 'four.jpg',
    weeklyDistribution: 'five.jpg', weeklyPowertrain: 'six.jpg',
    weeklyOperators: 'seven.jpg',
  });
  assert.equal(output.drafts[1].sources.dailyOnTimePct.length, 7);
  assert.match(output.drafts[0].caption, /A bus & its timetable/);
  assert.match(busWeekSvg(pack.busWeek), /33 in every 100/);
  assert.doesNotMatch(busWeekSvg(pack.busWeek), /TARGET/);
  assert.match(weeklyTargetSvg(pack.busWeek), /19.6 points short/);
  assert.match(weeklyTargetSvg(pack.busWeek), /87% TARGET/);
  assert.match(weeklyTargetSvg(pack.busWeek), /WECA 2026-27 area target/);
  assert.match(weeklyTargetSvg(pack.busWeek), /SOURCE: EP SCHEME V7.02, APPENDIX 5, TABLE 9/);
  assert.equal(output.drafts[1].slides.length, 6);
  assert.match(output.drafts[1].slides[0].altText, /100 squares/);
  assert.match(weeklyDaysSvg(pack.busWeek), /Best day: Sunday/);
  assert.match(weeklyDaysSvg(pack.busWeek), /Worst: Monday/);
  assert.match(weeklyDistributionSvg(pack.busWeek), /1 in 10 was over/);
  assert.match(weeklyDistributionSvg(pack.busWeek), /8.0 min late/);
  assert.match(weeklyDistributionSvg(pack.busWeek), /8 in 10 readings/);
  assert.doesNotMatch(weeklyDistributionSvg(pack.busWeek), /WECA TARGET/);
  assert.match(weeklyPowertrainSvg(pack.busWeek), /40.0% of readings/);
  assert.match(weeklyPowertrainSvg(pack.busWeek), /DIESEL \/ OTHER/);
  assert.match(weeklyPowertrainSvg(pack.busWeek), /5.7 percentage points apart/);
  assert.match(weeklyOperatorsSvg(pack.busWeek), /Same week/);
  assert.match(weeklyOperatorsSvg(pack.busWeek), /Stagecoach West/);
  assert.match(weeklyOperatorsSvg(pack.busWeek), /THIS ROUNDUP/);
  assert.match(botSaidSvg(pack.botSaid), /FIRST BRISTOL · LIVE DATA/);
  assert.match(output.drafts[1].caption, /19.6 points below/);
  assert.match(output.drafts[1].caption, /2026-27 87% annual area target/);
  assert.match(output.drafts[1].caption, /40.0% of identified readings/);
});

test('single-card mode needs no weekly data and emits one draft', () => {
  const single = { generatedAt: '2026-08-02T12:00:00Z', botSaid: pack.botSaid };
  validatePack(single, 'bot-said');
  assert.throws(() => validatePack(single), /busWeek/);
  const output = manifest(single, { botSaid: 'one.jpg' }, 'bot-said');
  assert.equal(output.drafts.length, 1);
  assert.equal(output.drafts[0].kind, 'bot-said');
  assert.equal(output.drafts[0].file, 'one.jpg');
});

test('weekly mode needs no bot post and emits all six ordered slides', () => {
  const weekly = { generatedAt: '2026-08-04T12:00:00Z', busWeek: pack.busWeek };
  validatePack(weekly, 'weekly');
  const output = manifest(weekly, {
    weeklyHeadline: 'one.jpg', weeklyTarget: 'two.jpg',
    weeklyDays: 'three.jpg', weeklyDistribution: 'four.jpg',
    weeklyPowertrain: 'five.jpg', weeklyOperators: 'six.jpg',
  }, 'weekly');
  assert.equal(output.drafts.length, 1);
  assert.equal(output.drafts[0].kind, 'weekly-carousel');
  assert.deepEqual(
    output.drafts[0].slides.map(slide => slide.role),
    ['headline', 'target', 'daily-detail', 'distribution', 'powertrain', 'operator-comparison'],
  );
  assert.equal(output.drafts[0].slides.length, 6);
});

test('quote autofit never truncates and refuses illegible text', () => {
  const long = Array.from({ length: 36 }, (_, index) => `word${index}`).join(' ');
  const layout = quoteLayout(long);
  assert.ok(layout.fontSize >= 42);
  assert.ok(layout.lines.length <= 7);
  assert.equal(layout.lines.join(' '), long);
  assert.throws(() => quoteLayout('word '.repeat(500)), /minimum legible/);
  assert.doesNotMatch(botSaidSvg({ ...pack.botSaid, postText: long }), /…/);
});

test('Christmas week with no bus service on 25 Dec validates, renders, and formats alt text', () => {
  const christmasPack = {
    ...pack,
    busWeek: {
      ...pack.busWeek,
      startDate: '2026-12-20',
      endDate: '2026-12-26',
      serviceDays: 6,
      qualification: { ...pack.busWeek.qualification, service_days: 6 },
      daily: [61, 62, 63, 64, 65, null, 67],
    },
  };
  validatePack(christmasPack);
  const headline = busWeekSvg(christmasPack.busWeek);
  assert.match(headline, /6 days measured/);
  const dailySvg = weeklyDaysSvg(christmasPack.busWeek);
  assert.match(dailySvg, /Best day: Saturday\./);
  assert.match(dailySvg, /Worst: Sunday\./);
  assert.match(dailySvg, /over 6 service days/);
  assert.match(dailySvg, /no bus/);
  assert.doesNotMatch(dailySvg, />0\.0</);

  const christmasFirst = {
    ...christmasPack.busWeek,
    startDate: '2026-12-25',
    endDate: '2026-12-31',
    daily: [null, 62, 63, 64, 65, 66, 67],
  };
  const firstDailySvg = weeklyDaysSvg(christmasFirst);
  assert.match(firstDailySvg, /Best day: Thursday\./);
  assert.match(firstDailySvg, /Worst: Saturday\./);

  const output = manifest(christmasPack, {
    botSaid: 'one.jpg', weeklyHeadline: 'two.jpg',
    weeklyTarget: 'three.jpg', weeklyDays: 'four.jpg',
    weeklyDistribution: 'five.jpg', weeklyPowertrain: 'six.jpg',
    weeklyOperators: 'seven.jpg',
  });
  const dailySlide = output.drafts[1].slides.find(slide => slide.role === 'daily-detail');
  assert.match(dailySlide.altText, /Fri no service/);
  assert.match(dailySlide.altText, /Sat 67\.0 percent/);
  assert.match(output.drafts[1].caption, /over 6 days/);
  assert.deepEqual(output.drafts[1].sources.dailyOnTimePct, [61, 62, 63, 64, 65, null, 67]);

  assert.throws(() => validatePack({
    ...christmasPack,
    busWeek: { ...christmasPack.busWeek, serviceDays: 7 },
  }), /serviceDays/);
  assert.throws(() => validatePack({
    ...pack,
    busWeek: { ...pack.busWeek, serviceDays: 6 },
  }), /serviceDays/);
  assert.throws(() => validatePack({
    ...christmasPack,
    busWeek: { ...christmasPack.busWeek, serviceDays: 5, daily: [61, 62, null, 64, 65, null, 67] },
  }), /daily/);
  assert.throws(() => validatePack({
    ...christmasPack,
    busWeek: { ...christmasPack.busWeek, daily: [61, 62, 63, 64, 65, 'bad', 67] },
  }), /daily/);
});

