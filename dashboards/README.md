# Dashboard cards

Ready-made cards for Fitbit Aria Reborn. The example below uses demo data.

![Example dashboard](example.png)

| File | What it shows | Needs |
| --- | --- | --- |
| [`person-card.yaml`](person-card.yaml) | One person: weight, body fat and BMI tiles with 10-day sparklines, 90-day weight and body fat graphs, BMI gauge | Nothing extra |
| [`person-card-apexcharts.yaml`](person-card-apexcharts.yaml) | One person: daily weight dots, weekly average trend line, weekly body fat on a second axis | [ApexCharts Card](https://github.com/RomRider/apexcharts-card) from Settings → Marketplace |
| [`household-card.yaml`](household-card.yaml) | Everyone's weight on one graph, plus the scale's latest weigh-in and battery | Nothing extra |

## Adding a card

1. Open a dashboard, click the pencil (**Edit dashboard**), then **Add card**.
2. Scroll to the bottom and choose **Manual**.
3. Paste the contents of one of the files above.
4. Replace the example names with yours:
   - `alex` (and `sam` in the household card): the person's profile name, in
     lowercase with spaces turned into underscores. "Mary Jane" becomes
     `mary_jane`, giving `sensor.mary_jane_weight`.
   - `aria_0a1b2c`: your scale's id, shown in its entity ids on the scale's
     device page.
   - The `heading:` and `title:` text is free to change.
5. Click **Save**. Add one person card per person.

## Notes

- The graphs use Home Assistant's long-term statistics, which are kept
  indefinitely, so they fill in as weigh-ins accumulate. The small tile
  sparklines use detailed history, which Home Assistant keeps for 10 days by
  default.
- Weights are stored in kg. To show pounds or stone, open the weight sensor,
  click the gear icon and change **Unit of measurement**. All the cards
  follow, including the ApexCharts card.
- Daily body fat readings from bathroom scales vary a lot, so the body fat
  graphs show weekly averages.
- BMI gauge colours follow the standard adult ranges (under 18.5, 18.5–25,
  25–30, 30 and over). BMI isn't meaningful for children.
