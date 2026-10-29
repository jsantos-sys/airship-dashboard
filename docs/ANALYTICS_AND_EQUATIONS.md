# Analytics and equations

All calculations are engineering aids. Validate units, source semantics and limits against the final UAV configuration and the approved flight-test plan.

## Electrical power

```text
P [W] = V [V] x I [A]
```

## Consumed energy

The implementation integrates electrical power using the frame interval:

```text
E [Wh] = sum(P x dt_hours)
```

## Horizontal speed

```text
v_h = sqrt(v_x^2 + v_y^2)
```

## Wind magnitude

```text
|v_w| = sqrt(w_x^2 + w_y^2)
```

## ESC rotational-speed spread

```text
RPM spread [%] = (RPM_max - RPM_min) / RPM_mean x 100
```

This is intended as a quick imbalance indicator, not as a propulsion diagnostic by itself. Correlate with current, temperature, command/throttle and vibration.

## Estimated endurance

```text
remaining_energy_Wh = battery_capacity_Wh x SOC_fraction
endurance_h = remaining_energy_Wh / recent_mean_power_W
```

## Estimated range

```text
range_km = endurance_h x groundspeed_mps x 3.6
```

## Return-energy margin

The current prototype compares straight-line distance to Home with estimated range. Future live integration should include route geometry, wind, reserve policy, contingency margin and mission constraints.

## Thresholds

Threshold rules live in `config/thresholds.yaml`. They are placeholders for engineering review and are intentionally separate from ArduPilot flight-critical failsafes.
