# Directional ERP markings in Google My Maps

Use a **transverse gate** from edge to edge of the charged carriageway and a **short upstream arrow** pointing toward it. Put the road, signed direction or destination, and any ramp or deck qualifier in the gate title. Put the operating schedule in its details. Keep the gate visible outside charging hours so it still serves as a location reference.

| Marking | What it communicates | Where it falls short |
| --- | --- | --- |
| Transverse gate | Where a vehicle crosses and which lanes it crosses on | The bar is symmetric. It needs a direction label or arrow. |
| Approach arrow | Which carriageway and direction lead into the gate | A plain line has no visible heading. A long line can look like a tolled road segment. |
| Pin | A compact, tappable overview marker | The icon can obscure a median or ramp and cannot show lane coverage. |
| Area box | An area of interest | A fill can imply that the whole area is charged, including nearby or vertically overlapping roads. |

## Representation decision (December 2026)

The design-test round compared four gantry representations side by side: a small directionless ERP plate (V1), the bare transverse line (V2), the line stroke with an offset plate (V3), and the clog-style wide plate with a directional badge (V4). Verdict (2026-12-15, with zoom screenshots): the product look is the E|R|P sign-plate logo (`assets/erp-icons/erp-sign-plate.png`) at scale 0.09 (reduced 20% from 0.1125 on 2026-12-19; originally 0.15 on 2026-12-15) with a display-space-center anchor and a compact base-rate description — the `erpmap-sync --from-joined` production default. The wide-plate treatment and the larger plate sizes are retired: at working zooms they read far too large. Lines are not required: the sync surface is points-only (every programmatic line wire was server-rejected with HTTP 400), and the KML importer remains the manual path should line geometry ever be needed.

## Placing the mark

- Start with LTA’s gantry or charging-location ID and direction, then verify the crossing and served lanes against current road alignment and signs. DataMall’s September 2026 gantry dataset represents physical structures as lines across carriageways. The rate table also groups some IDs under one rate column. Verify each physical crossing separately. [LTA DataMall](https://datamall.lta.gov.sg/content/datamall/en/static-data.html) · [LTA rate table](https://onemotoring.lta.gov.sg/content/dam/onemotoring/Driving/ERP/ERP_rates_tables/2026.11.21-ERP%20Rates_23%20Nov%20to%2031%20Dec%202026.pdf)
- End the bar at the verified charged-lane edges and keep the arrow on the upstream approach. On curves, use the local direction of travel. At forks, keep the arrow on the confirmed branch and out of merge or diverge tapers. Map a charged slip lane separately when it has its own crossing. Where roads stack, identify the deck, tunnel or ramp in the title and trace the approach from a visible split when space permits. If the evidence cannot distinguish the lanes or level, withhold the precise gate.
- From **1 January 2027**, LTA is moving to ERP 2 charging locations marked by blue road symbols and signs. Reverify the charged carriageway and location against current LTA information and road signs before carrying a legacy gantry mark forward. [LTA ERP 2 transition announcement](https://www.lta.gov.sg/content/ltagov/en/newsroom/2026/12/news-releases/erp-2-transition-from-1-jan-27.html) · [LTA markings and signs](https://www.lta.gov.sg/content/ltagov/en/newsroom/2026/9/news-releases/new-road-markings-signs-erp-2-transition-oct-26.html)

## Charging schedules

- Show recurring day groups and exact Singapore-time windows, vehicle class, effective dates and the official source. Use the published intervals, including shorter slots where present. A window of 07:30–08:00 includes 07:30 and excludes 08:00. Show “no charge” for confirmed off hours or S$0 slots and “check LTA” for missing, expired or conflicting information. [OneMotoring ERP guidance](https://onemotoring.lta.gov.sg/content/onemotoring/home/driving/ERP/ERP.html) · [LTA rate table](https://onemotoring.lta.gov.sg/content/dam/onemotoring/Driving/ERP/ERP_rates_tables/2026.11.21-ERP%20Rates_23%20Nov%20to%2031%20Dec%202026.pdf)
- Apply date-specific exceptions to the recurring schedule. As checked on 11 December 2026, OneMotoring says ERP is off on Saturdays, Sundays and public holidays, with a 13:00 cutoff on specified holiday eves. The page names different Hari Raya eves in two sections. Confirm the specific date with LTA before showing a rate for that exception. LTA’s temporary school-holiday rates apply at selected locations and times from 23 November to 31 December 2026. [OneMotoring ERP guidance](https://onemotoring.lta.gov.sg/content/onemotoring/home/driving/ERP/ERP.html) · [LTA holiday rate adjustment](https://www.lta.gov.sg/content/ltagov/en/newsroom/2026/11/news-releases/revised-erp-rates-from-23-nov-26.html)

## My Maps prototype

[Download the synthetic KML](../examples/directional-gantry.kml). It includes a northbound bar and arrow, pin and box comparisons, and grey road guides for the demo carriageways and bypass. Every feature is fictional. The gate’s description illustrates a two-slot schedule.

Google documents KML import for points, lines and shapes, with a 5 MB unzipped limit. Its importer may drop time elements, MultiGeometries, folders and rich balloons. The prototype uses one geometry per placemark, plain descriptions and an arrowhead drawn from vertices. Treat styles as preferences and confirm them after import. KML `TimeSpan` describes a date/time extent. Use a static schedule in My Maps and maintain it when rates change. [Google My Maps import help](https://support.google.com/mymaps/answer/3024836?co=GENIE.Platform%3DDesktop&hl=en) · [Google KML reference](https://developers.google.com/kml/documentation/kmlreference#timespan)

**Locally verified.** The file passes KML 2.2 schema validation and contains nine single-geometry features. The bar spans the fictional northbound edges, clears the opposing and bypass guides, and the arrow tip sits upstream and points toward the bar. The polygon ring is closed. Live import and rendering are pending.

**Live checks.** In a disposable desktop My Maps layer, import the KML and confirm all nine features, line widths, colours, fill, names and schedule text. On Android, open **Google Maps → You → Maps** and check the overview and road-level zooms in light and dark themes. Tap the gate to check that the direction and schedule are readable. The 13 m bar spans roughly 6 nominal map pixels at zoom 16 and 22 at zoom 18 near Singapore. At overview scale the stroke can obscure adjacent lanes or visually merge with the arrow tip. Use the legend or a separate overview pin layer if selection is difficult, and zoom in to verify the carriageway. [Google Maps Android help](https://support.google.com/maps/answer/3045850?co=GENIE.Platform%3DAndroid&hl=en)

Programmatic republish of a layer (plan/apply against a spec, with canary and containment gates) runs through `erpmap-sync` — see the [Sync pipeline](USAGE.md#sync-pipeline) section in docs/USAGE.md.
