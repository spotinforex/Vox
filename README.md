# Vox

**A marketplace you can call.**

Vox lets farmers and buyers in Nigeria trade produce over an ordinary phone call. No app, no data, no smartphone. A farmer calls to list what they have. A buyer calls to find it. Vox talks to both, helps them agree a price and a pickup plan, and sends each side a receipt.

## Why Vox

Many farmers sell through middlemen because they can't see what buyers will pay or reach buyers directly. Most marketplace apps assume a smartphone, mobile data and the ability to read. A phone call works for everyone.

## How a deal works

1. **A buyer calls** and says what they want, for example cassava, 50 bags.
2. **Vox finds the best matches** and reads them out: where the farmer is, how much they have and the asking price.
3. **The buyer names a price.** Vox rings the farmer, who can accept or counter. They go back and forth for up to three rounds.
4. **They agree on delivery.** Vox settles the pickup date, time, place and payment method with both sides, again for up to three rounds.
5. **Both get an SMS receipt.** If the two sides can't agree, a person from the Vox team steps in.

```mermaid
flowchart TD
    A[A buyer or farmer calls Vox] --> P[Optional: ask for the going market price]
    P --> B[Vox finds matching produce]
    B --> C[Buyer names a price]
    C --> D[Vox calls the farmer]
    D --> E{Price agreed within 3 rounds?}
    E -- Yes --> F[Vox agrees pickup date, time, place and payment with both sides]
    F --> G{Terms agreed within 3 rounds?}
    G -- Yes --> H[Both sides get an SMS receipt]
    E -- No --> I[A Vox team member steps in]
    G -- No --> I
```

## What Vox can do

**For farmers**

- Register by phone in a minute. Vox knows returning callers and greets them by name straight away.
- List produce by the bag, the way farmers actually count it. Vox asks how heavy a bag is and does the conversion.
- Change a price, update the stock or cancel a listing at any time.
- Say where the farm is. Vox understands all 36 states and the FCT, and asks "Did you mean...?" when it isn't sure what it heard.
- Ask for the going market price before setting a price, so listings are fair.
- Hear when a buyer is interested and decide on the spot.

**For buyers**

- Ask what is available and hear the three cheapest matches. Vox never reveals the lowest price a farmer will accept, or anyone's phone number.
- Ask what a crop normally sells for before making an offer.
- Make an offer, then counter or accept when the farmer replies.
- Ask Vox about the status of their orders at any time.

**Keeping deals fair and fresh**

- Stock is held while an order is in progress, so the same bags can't be promised twice.
- Vox knows which crops spoil quickly. Expired listings disappear from search, and it warns if a pickup date is too late for fresh produce.
- When callers ask for a standard price, Vox checks recent Nigerian market price reports (saving answers for a day so calls stay quick) and shares the source and date.
- Prices and agreements are handled by fixed rules, not by the AI's opinion, so Vox never makes up a price.

**When things go wrong**

- If someone doesn't pick up, Vox tries again, then sends a short SMS.
- If a call drops in the middle of a deal, Vox calls back once to carry on.
- Someone who missed a negotiation hears a quick recap and can continue where they left off.
- Orders can be cancelled before they're complete, and the other side is told.
- A limit on orders per phone number per hour protects against abuse and runaway call costs.

**For the Vox team**

- A live dashboard shows listings, orders, deals that need a human, and a transcript of every conversation.

## Built with

- **Twilio** for phone calls and speech: Voice, ConversationRelay and SMS
- **Backboard** for the AI that holds the conversation
- **FastAPI** (Python) for the server
- **Supabase (PostgreSQL)** for data, with a local SQLite fallback
- **Public Nigerian food price data** (WFP via HDX, with Opaindex as backup) for market price checks

## Try it

Call the Vox demo line: **[add demo number here]**

Say you're a farmer to list something, or a buyer to look for it. Vox currently speaks English. Local languages are on the roadmap.

**Testing via browser**

You can also place a test call straight from the dashboard using your computer's microphone and speakers. Enter a test caller ID (or a phone number starting with `+`) and click **Start test call**. To test both sides, open two tabs with different test IDs: one as a seller to check market prices and list produce, and the other as a buyer to search and see it appear live. Transcripts show up right below the call panel. For full features like outbound negotiation callbacks and SMS receipts, call the phone number directly.

## Run it yourself

You will need Python 3.13 or newer, [uv](https://docs.astral.sh/uv/), a Twilio account with a voice number, a Backboard API key, and a public web address for your computer, such as an ngrok or dev tunnel link.

```powershell
uv sync
copy .env.example .env      # then fill in your keys
.venv\Scripts\python.exe -m uvicorn main:app --port 8000
```

Then:

1. In the Twilio Console, set your number's voice webhook to `https://<your-public-host>/voice`.
2. Call the number.
3. Open `http://localhost:8000/dashboard` to watch deals appear.

To run it in Docker instead:

```powershell
docker build -t vox .
docker run --rm -p 8000:8000 --env-file .env vox
```

Run the tests with `.venv\Scripts\python.exe -m unittest discover -s tests -v`.

## What's next

- Local languages, including Pidgin, Igbo and Yoruba
- Mobile money payments and escrow
- More crops, more states
- Onboarding through cooperatives and extension agents
- Delivery partners
