# Weather and depot story gates

Weather uses only the fresh area observation already supplied by WeatherService.
The writer sees qualitative conditions, area and observation time. Routine wind,
humidity, visibility and temperature figures are omitted; temperature is retained
only at 3 C or below / 25 C or above. Mild cloudy weather is ineligible. Poor
visibility alone never establishes fog. Unrecognised observation formats are
omitted. These are editorial thresholds, not official weather warnings.

Depot subjects need the bus's garage from the fleet data and exact reported-stop
coordinates. Garages with a reviewed yard boundary use its centre; the fleet
names "Bath", "Weston" and "Keynsham" map by hand to their reviewed yards.
Garages without a reviewed boundary (Marlborough Street, Wells, and other
operators' garages such as Stagecoach West's Gloucester) use their town centre,
keyed by operator, and the evidence says so. The approximate straight-line
stop-to-garage distance must be at least DEPOT_STORY_MIN_KM (default 8; allowed
5-200). Unknown garages, missing coordinates and low-confidence events are
ineligible. The distance does not establish an unusual allocation, distance
travelled, departure or return. Matching operator and garage combinations
also attach a checked `depotFact` from `depot-facts.ts`. New names need a hand
mapping, never fuzzy matching.

Traffic subjects require a reading at most 2 minutes old (inclusive) on a
nearby road segment that is:
- moving slowly or very slowly (any time);
- moving "a little slower than on a clear road" while the bus is at least
  3 minutes late (any time); or
- moving freely while the bus is at least 5 minutes late during daytime
  (`07:00`–`18:59` UK time, any day).

Deterministic tests cover mapping, evidence scope, missing inputs and observed
weather descriptions. The recorded 74-call audition baseline in
`tests/fixtures/audition/baseline.json` includes weather, depot and traffic
cases.
