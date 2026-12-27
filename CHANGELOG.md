# Changelog

## 0.3.0-beta.8 (candidate)

- Use the database energy reader on canonical lean summaries for sidebar, history and
  short raw windows. Carry the accepted register baseline across chart boundaries
  and use later readings to confirm resets without counting future energy.
- Keep measured subtotals during outages. Separate known gap amounts from plotted bars,
  flag possible losses and distinguish missing observations from measured zero.
- Compact the meter breakdown with grid icons and connecting lines. Check sidebar coverage
  through the last closed half hour so ongoing periods do not automatically show Partial.
- Preserve legacy schema reads, gauge queries, saved meters, hierarchy and HA controls.
  No database migration or change to canonical view names is included.
