# NumberHub reseller bots

This project lets anyone who already has customers run their own Telegram shop bot that sells virtual phone numbers for SMS verification. The bot has the reseller's name, the reseller's prices and the reseller's customers. NumberHub supplies every number through its [public API](https://numberhub.io/api-docs/), billed to the reseller's own NumberHub wallet with the reseller's own API key.

One Python process runs everything: the builder bot where resellers create their shops, every reseller's shop bot, and the background loops that keep orders in step with NumberHub.

```
customer ──▶ @their_shop_bot ──────────────▶ NumberHub API (the reseller's key)
             customer balance, kept here       numbers, SMS codes, and the hold and
             (the reseller tops it up)         charge on the reseller's wallet
```

Contents

1. [How it works](#how-it-works)
2. [What customers see](#what-customers-see)
3. [Guide for resellers](#guide-for-resellers)
4. [Money rules](#money-rules)
5. [Install and run](#install-and-run)
6. [Deploy on a Linux server](#deploy-on-a-linux-server)
7. [Operating the platform](#operating-the-platform)
8. [Tests](#tests)
9. [Project layout](#project-layout)
10. [Troubleshooting](#troubleshooting)

## How it works

There are two kinds of bots and two kinds of money.

The builder bot belongs to the platform (you). A reseller opens it, sends a bot token from @BotFather and a NumberHub API key, picks a commission, and their shop bot starts selling within a minute. The builder bot is optional: without `BUILDER_BOT_TOKEN` the process runs the shop bots that already exist and nobody can create new ones.

There is a shorter way in too, the hosted path: in @TheNumberHubBot a NumberHub customer taps 🤖 Your own bot and sends only the bot token. NumberHub creates the API key on their account itself and hands both to this platform through its provisioning listener (`app/provision.py`, below). The shop that comes out is the same as one made in the builder.

A shop bot belongs to one reseller. Their customers buy numbers in it, and the reseller manages it from an admin panel inside the same bot.

Customer balances live in this project's database. Customers pay the reseller however the reseller likes (cash, bank transfer, crypto, anything), and the reseller adds that amount to the customer in the admin panel. The reseller's NumberHub wallet is separate: NumberHub holds and charges it for every number the shop buys. The reseller's profit is the difference between what customers are charged and what NumberHub charges.

Tech used:

| Part | What it is |
|---|---|
| Language | Python 3.11 or 3.12 |
| Telegram | aiogram 3, long polling (one `Bot` and `Dispatcher` per shop, all in one asyncio loop) |
| Database | SQLite through SQLAlchemy 2 (async, aiosqlite), WAL mode |
| HTTP | httpx, to the NumberHub API at `https://api.numberhub.io/v1` |
| Secrets at rest | Fernet (`cryptography`): bot tokens and API keys are stored encrypted with `SECRET_KEY` |
| Settings | pydantic-settings, read from the environment or `.env` |

Nothing listens on a public port. The process makes outgoing connections to Telegram and NumberHub, so the server needs no open inbound ports. The one exception is optional: with `PROVISION_SECRET` set, the hosted path's listener runs on `127.0.0.1` only (`PROVISION_PORT`, 8097), and every request must carry that secret. It creates, reconnects, lists, pauses and resumes shops with the same checks as the builder.

Background loops in `main.py`:

| Loop | Every | What it does |
|---|---|---|
| sync | 5 s (`SYNC_INTERVAL_SEC`) | For each shop with open orders, 8 shops at a time, even while its Telegram bot is reconnecting: one `GET /orders?limit=100`, plus a few `GET /numbers/{id}` per pass for live orders older than the newest 100. It copies status, number and codes into the local order, settles orders that ended, sends codes to customers, and refreshes the live order card (at most every 20 s unless something changed). A 429 or a key problem backs that shop off instead of retrying every 5 s |
| sweep | 30 s | Settles any ended order still unsettled, finishes purchases whose outcome was unclear, and cancels any number nobody holds money for (see [Money rules](#money-rules)) |
| warm | 120 s | Refreshes the "from" price of the 20 popular apps for each shop, one request every 0.5 s, so the app picker can show `WhatsApp · $0.24+` without waiting |

NumberHub allows 60 requests per 10 seconds per API key. One sync request per shop every 5 seconds plus the warm loop stays well under that.

## What customers see

Everything below is in the customer's Telegram language when it is one of the 14 supported ones (English, Russian, Arabic, Spanish, Portuguese, French, Indonesian, Hindi, Bengali, Turkish, Persian, Urdu, Chinese, Vietnamese). Customers can switch with 🌐 Language. Customers never see the word NumberHub; the shop is the reseller's.

1. Menu. A welcome line (the reseller can write their own), the customer's balance, and buttons for buying, 🔁 buying the same app and country again, 🧾 My orders, 💰 Balance and 🌐 Language.
2. Pick an app. The 20 most used apps are one tap away with their icon and the cheapest price, for example `💬 WhatsApp · $0.24+`. Below them: 🔥 More popular apps (32 more well-known apps such as LinkedIn, WeChat, Shopee and Binance, picked by hand because NumberHub ranks only the top of its catalog), 🔤 All apps A to Z (a letter grid; each letter lists its apps alphabetically, 30 per page) and ❓ Any other app for sites that are not listed. Typing a name on any screen searches, so `tik` finds TikTok.
3. Pick a country. Countries come best first: in stock and delivering well, then weaker ones, then countries with no number free right now (marked ⏳; buying one queues the order until a number appears). Each button shows the customer's price, for example `🇺🇸 USA · $0.39`. Typing a country name filters the list.
4. Confirm. The price, a line that says the customer is charged only if the code arrives, and the customer's balance. If the balance is too low, the screen says how to top up.
5. The order card. The number (tap to copy), a 20 minute countdown, and the code as soon as it arrives. The code is also sent as a separate message. When an app verified by phone call, the "code" is the caller's number, and the card says to type its last 6 (or 4) digits. A cancel button unlocks after about 2 minutes (NumberHub refuses earlier cancels) and shows the seconds left until then. The card updates by itself.
   Where an app's codes rarely arrive in the chosen country (under 10% of numbers in the last 30 days), the screen says so before the purchase and offers up to three countries where that app's numbers do get their code, best first. The customer can still buy.
6. No code means no charge. If the time runs out or the customer cancels, the reserved amount goes back and the customer gets a message saying so.
7. 🧾 My orders. Every order with the date and time it was made (in the shop's time zone) and its result: ✅ delivered and charged, ❌ ended with no code and not charged. An order that is still running carries no mark. The order's card repeats when it was ordered.

Under 💰 Balance customers see their ID and, when the shop takes automatic payments (built in, or the reseller's own gateway), a 💳 Add balance button that tops them up by crypto on the spot (see Automatic payments). Without one, the ID is what they send to the reseller when they want to top up. The shop bot only works in private chats; in a group it stays silent, so nobody's number or code is shown to the group.

## Guide for resellers

### What you need

1. A Telegram bot token. In Telegram open @BotFather, send `/newbot`, choose a name and a username, and copy the token (it looks like `123456789:AAH...`).
2. A NumberHub API key with money in the wallet. Sign in at [numberhub.io](https://numberhub.io), open Account, then API keys, then Create key, and leave every permission ticked (the shop needs catalog, orders read and write, and wallet). The key starts with `nh_`. One key per bot is a good habit. A daily spend limit on the key is a good safety net: it counts what your numbers really cost, and numbers that got no code don't use it up.

### Create your bot

Open the builder bot and tap ➕ Create my bot. It asks for three things:

1. The bot token. The builder deletes your message as soon as it has read it and checks the token with Telegram. If the bot used a webhook somewhere else, the builder switches it over.
2. The API key. It is deleted from the chat too and checked live against NumberHub, permission by permission, and your wallet balance is shown. After three rejected keys in 10 minutes the builder asks you to wait: a burst of bad keys from one server makes NumberHub block that server, which would stop every shop.
3. Your commission: tap 20%, 30% (marked ⭐, the default), 50% or 100%, or type any number from 0 to 300.

Your own @username becomes the shop's support contact, so customers know who to send their ID to. You can change it in the admin panel.

If you revoke the bot's token in @BotFather, tap ➕ Create my bot again and send the new token of the same bot. The builder recognises the bot and reconnects it with all its customers, balances and orders; nobody else can take over a bot you connected.

Your bot starts selling immediately. 🤖 My bots in the builder lists your bots (up to 3 per person) with sales, profit and status, and lets you pause or resume a bot or replace its API key. A paused bot stops selling but keeps running: customers are told it is paused, and orders bought before the pause still get their codes and can still be cancelled. While the bot has open orders, a new API key must come from the same NumberHub account, because those orders live there; the builder checks this.

### Or: from the NumberHub bot

If you already use NumberHub, open @TheNumberHubBot and tap 🤖 Your own bot, then send your bot token. That is all: NumberHub creates an API key for your shop on your own account (named `Shop bot @yourbot`, with only the permissions a shop needs), and your bot is live a minute later with a 30% commission you can change in `/admin`. The same screen lists your bots with their week and lets you pause or resume them. You need one paid top-up on your NumberHub account first, because your shop sells from that balance.

### Your admin panel

Open your own shop bot and send `/admin`, or tap ⚙️ Admin panel in the menu (only you see that button). The panel shows customers, sales and profit for today, 7 days and 30 days, your NumberHub wallet balance, your share link, and your commission with a worked example. The buttons:

| Button | What it does |
|---|---|
| 📊 Statistics | The last 30 days: sales and profit, numbers given against codes delivered, why purchases did not go through, your best apps, customers, payments. Also the switch for the morning report: yesterday in one message, sent only on days your shop was used |
| ➕ Add balance | Send `customer-ID amount`, for example `123456789 5`, or use `@username` instead of the ID |
| ➖ Remove balance | The same format. Money reserved by an open order cannot be removed |
| 👥 Customers | The latest 25 customers with their IDs and balances, and 🔎 **Look up a customer**: send an ID or `@username` to see that customer's balance, what is reserved, what came in and what was charged, every order with its date and how it ended (delivered and charged, or ended with nothing delivered and **not charged**), and the wallet history row by row. This is how you answer "my balance did not come back" |
| 🕒 Time zone | The zone every date in your bot is shown in: order dates for your customers, and the dates in this panel. One tap for WIB, WITA, WIT or UTC, or send any UTC offset (`+7`, `-5`, `+5:30`). Until you set one, a shop that shows prices in rupiah reads Jakarta time and every other shop UTC |
| 🔗 My link | One button of your own (a text and an `https://` link, or a Telegram `@username`) that stays under the menu, on the price screen of a number and on every order card: your channel, your group, your rules. You set it once instead of sending the link to everyone again and again |
| 📢 Channel | Posts to your own channel each time a customer receives a code (one-time numbers, each SMS on a rented number, and email) and each time a top-up is added (each can be switched off). Add your bot to the channel as an administrator with the right to post messages, then forward the bot any post from that channel. A post never shows who the customer is: the number is masked (`+62831•••••113`) and a top-up shows a masked ID only |
| 📣 Broadcast | Sends your message to every customer of this bot. You see the message and how many customers get it first, and nothing goes out until you tap ✅ Send |
| 💲 Commission | Your commission, and a commission of its own for email codes, proxy data, rented numbers and eSIM. It applies to new purchases only |
| 💳 Payments | Built-in USDT payments (one switch, nothing to set up), automatic crypto top-ups with your own OxaPay or @CryptoBot, and manual deposits customers ask for in the bot (all below). Also a minimum, the recent payments, and the deposits that wait for you |
| 🏷 Custom prices | Your own price for one app, or for one app in one country: a fixed price (`0.35`) or its own commission (`10%`). Also a profit cap: the most you earn on one number |
| 🗂 Country list | Three choices for the list your customers pick a country from. **Success %**: how often a number for that app and country got its code in the last 30 days, shown on the country's button and on the price screen (a country with too few numbers sold to know shows none). **Countries with no number right now**: hidden (a typed country name still finds them), or listed with ⏳ (a customer can order, the bot keeps looking and nothing is charged meanwhile, but such an order rarely ends with a code). They are hidden until you list them. **Carrier choice**: in a country with more than one carrier a customer can choose the carrier of their number (Telkomsel or Indosat in Indonesia, for example); the choice is kept for that app and country, and a carrier with no number right now is marked ⏳. The success % and the carrier choice are off until you choose |
| 📝 Welcome text | Replaces the greeting on the menu |
| 🆘 Support contact | A `@username` or an `https://` link. Customers see it on their balance screen |
| 🚫 Block / unblock | A blocked customer cannot use the bot |

A prompt (welcome text, commission, a gateway key and so on) takes your next message for 15 minutes. After that, or as soon as you tap another button or send a command, it closes: the message is not saved and the bot tells you so.

### How the commission works

Your commission is a percentage added on top of NumberHub's price for each country. With a 30% commission, a number NumberHub prices at $0.25 costs your customer $0.33 (rounded up to the cent) and you keep $0.08. The bot uses NumberHub's highest price for that route (`price_max`) as the base, so NumberHub can never charge you more for a sale than the customer paid.

### What a customer sees first

The screens open with what fits every customer, not with a list to scroll:

- **The menu**: 📱 Buy a number and 🔎 Search side by side, then the other products, 🧾 My orders and 💰 Balance, 💳 Add balance, 🌐 Language and 🆘 Support. A customer who has not bought yet reads one line first: they pay only when their code arrives.
- **The app list**: ❓ Any other app and 🔎 Search in the first row, then the popular apps, then all apps A to Z.
- **Search**: a button on the menu, the app list, long country lists, the rental lists and the eSIM list. Typing a name always worked; the button says so. On a list, the next text is searched in that list (a country, a rental country, what a rented number is for, an eSIM destination).
- **Email codes**: the first button is ✍️ Any website; the sites often asked for come under it.
- **A price the balance does not cover**: the first button adds the missing money (💳 Add $1.00) and the screen says how much is missing. Buy is offered when it can work. The same on every product.
- **Add balance**: the amounts start at the smallest payment your shop takes ($1, $2, $5, $10, $20, $50).
- **Rented numbers**: the countries asked for most come first.

### The way to the first payment

Most people who open a shop bot never pay. Three things work on that:

- **One tap to the missing money.** On a price the customer's balance does not cover, the button reads 💳 Add $1.00: it opens a payment for exactly what is missing, never less than the smallest payment your shop takes. After the payment, ▶️ Continue brings them back to the number. A shop that takes no automatic payment keeps the plain 💳 Add balance button.
- **You see where customers stop.** ⚙️ Admin panel → 📊 Statistics has "From a visit to a purchase": how many customers opened the bot, looked at what you sell, saw a price, tapped Buy, were short of balance, opened Add balance, started a payment, paid, and got what they bought. Each customer is counted once a day per step. You are not counted in your own shop.
- **QRIS from the same phone.** Under the QR the bot says how to pay it from the phone it is on: save the picture, open the bank or wallet app, choose QRIS, pick the picture from the gallery.

### A warning before your wallet runs out

Every sale is paid from your NumberHub wallet, so customers cannot buy once it is empty, whatever their balance in your bot. The bot tells you when your wallet falls under $1.00, or under what your sales cost in the last 24 hours: once a day, and only while customers are using your shop. The message says what your customers hold on their balances and whether their payments reach the wallet by themselves (built-in crypto does; your own gateway and manual deposits do not).

### A commission for each product

A commission that suits numbers costing a few cents is often too much for a rental or an eSIM that costs dollars. ⚙️ Admin panel → 💲 Commission lists what your shop sells, each with its own button:

| Product | Its commission |
|---|---|
| 📱 Numbers | The commission you chose when you made the bot |
| 📧 Email codes, 🌐 Proxy data, 📅 Rented numbers, 🌍 eSIM | Its own percent, from 0 up. Until you set one, it uses the commission for numbers |

- Send a percent to set it, or `-` to put a product back on the commission for numbers.
- A change applies to new purchases at once; an order keeps the commission it was bought at.
- The profit cap (the most you earn on one number) holds numbers and every product that uses the commission for numbers. A product with its own commission is priced by that commission alone, so a cap chosen for numbers does not cut what you earn on a 50 GB package.

### Back to the purchase after a top-up

When a customer looks at a number their balance does not cover, the bot remembers it for a day. Every "money added" notice (a payment that arrived, a deposit you approved, a balance you added) then starts with ▶️ Continue: the app and country, one tap from the Buy button. With nothing remembered it leads to the shop.

### One customer cannot use up your account

A number that gets no code costs its buyer nothing, so nothing slows a customer (or a script) that takes one after another. NumberHub judges your whole account on how many of your numbers get a code and pauses new numbers for all your customers when that falls too low. So a customer whose day holds 30 numbers and not one code, or 100 numbers with under 3% codes, gets no new numbers until the day has passed. Nothing is charged, email codes and proxy data still work for them, and you get one message with their ID. Sized on a month of all shops: the most numbers with no code at all in one customer's day was 21, and a busy honest day was 72 numbers with 6 codes.

### Email codes

Besides phone numbers, every shop sells **email codes**: a mailbox that receives one verification mail from one site. A customer taps 📧 Email codes, picks the site that sends the code (the most asked for are buttons, or they type its name, or **any website's address**, such as `example.com` or a pasted link: a mailbox can be opened for any site, and a typed address is shown back with a spelling check), picks a mail domain (✅ marks the ones that deliver best for that site) and confirms the price. They get an address to enter on the site; the code, and the confirmation link when the mail has one, arrive in the chat.

- Charged only when a mail arrives, like a number: the price is held with the order, charged once, and released when no mail comes or the customer cancels (possible two minutes after the mailbox was opened).
- The price is NumberHub's price for that mail domain plus your commission, rounded up to the cent.
- One customer may have 3 mailboxes waiting and ask for 10 an hour; a shop 50 an hour. A customer whose six mailboxes in a day all ended with no mail waits until the day has passed. NumberHub limits each account and pauses one whose mailboxes rarely get a mail, so a careless customer must not use up your limit.
- On by default. ⚙️ Admin panel → 📧 Email codes: on / off. The button also stays hidden while your NumberHub API lists no email sites.

**Every mailbox, for any website.** A customer types any website's address; the list of popular sites is only a shortcut. For that site the bot lists every kind of mailbox NumberHub has (about 47: gmail.com, icloud.com, mail.com, gmx, yandex and more), 10 to a page. First the ones that deliver best for the site (✅), then the names everybody knows, then the rest; the ones that deliver badly (⚠️) come last. Typing part of a name on that screen (`gmail`, `yandex`) finds a mailbox.

### Proxy data

Every shop also sells **proxy data**: residential IPs worldwide, bought in GB and used within the package's days (30). A customer taps 🌐 Proxy data, picks a package, confirms the price and gets a card with the host, the ports (HTTP and SOCKS5), a login and a password, three ready lines to paste (any country, one country, the same IP for a while), what is used and left, and a one-tap button that sets the proxy up in Telegram.

- **Paid when bought**, unlike a number: the customer's balance is charged as soon as NumberHub confirms the package, and your NumberHub wallet pays for it at the same moment. A purchase that does not happen charges nothing. A package cannot be cancelled or returned.
- The price is NumberHub's price for the package plus your commission, rounded up to the cent (your profit cap applies).
- The card shows the gateway's address in numbers, not a name: your shop stays your brand, and some apps refuse a name anyway.
- A customer may have 5 packages working at once. A lost reply from NumberHub is asked again with the same key: one package, charged once.
- On by default. ⚙️ Admin panel → 🌐 Proxy data: on / off. A package bought before it was switched off keeps working. The button stays hidden while your NumberHub API sells no packages.

### Rented numbers

Every shop also **rents numbers**: a number that is the customer's for 1 day, 3 days, 1 week or 1 month, with every SMS sent to it delivered in the chat, whoever sends it and whether it carries a code or not. A customer taps 📅 Rent a number, picks the country (the ones asked for most first), then for how long (only the periods that country has numbers for, each with its lowest price), then what the number is for ("Any service" receives every SMS), confirms the price and gets a card with the number, until when it is theirs, and its newest SMS.

- **Your NumberHub wallet pays when the number is rented.** The customer's price is held on their balance at that moment and charged as soon as the number can no longer be given back: at its first SMS, or when NumberHub's refund time is over.
- **A refund in the first minutes.** While no SMS has arrived, the customer can give the number back between the 2nd and the 20th minute. NumberHub refunds your wallet and the customer's hold is released, so they get back exactly what they paid. NumberHub decides: the bot releases the hold only on NumberHub's own answer to the cancel. After that time, or once an SMS has arrived, the rental runs to its end.
- The price is NumberHub's price for the period plus your commission, rounded up to the cent (your profit cap applies).
- A customer may rent 5 numbers at once, and a rented number does not count against the open orders a customer may have. A lost reply from NumberHub is asked again with the same key and the same period: one rental.
- A shop with nothing open but running rentals asks NumberHub for news every 15 seconds, so an SMS reaches the customer within about half a minute.
- On by default. ⚙️ Admin panel → 📅 Rented numbers: on / off. A number rented before it was switched off keeps working. The button stays hidden while your NumberHub API rents no numbers.
- Not in the bot yet: extending a rental.

### eSIM data

Every shop also sells **eSIM data plans**: mobile data for a trip, installed on the phone without a SIM card. A customer taps 🌍 eSIM data, picks a destination (the most asked for first, or by typing its name) and a plan (data, days, the shop's price), confirms, and gets the eSIM in the chat: a QR code, one-tap install buttons for iPhone and Android, and the two codes to type by hand.

- **Your NumberHub wallet pays when the plan is ordered.** The customer's price is held on their balance at that moment and charged when NumberHub reports the eSIM delivered, which is usually with the purchase itself. If NumberHub gives an order up it refunds your wallet, and the customer's hold is released.
- An eSIM that was delivered cannot be returned. The confirm screen says so, and asks the customer to check that their phone supports eSIM and is not locked to one carrier.
- The price is NumberHub's price for the plan plus your commission, rounded up to the cent (your profit cap applies).
- The QR code is drawn by the platform itself from the install code. How to install an eSIM is read from NumberHub each time its card is opened and is never stored in the shop's database.
- A plan that works in several countries shows in how many (🌍 139) and lists them on the confirm screen, with when its days start counting.
- A customer may have 3 eSIMs being prepared at once. A lost reply from NumberHub is asked again with the same key: one eSIM, charged once.
- On by default. ⚙️ Admin panel → 🌍 eSIM: on / off. An eSIM bought before it was switched off still opens. The button stays hidden while your NumberHub API sells no plans.
- Not in the bot yet: how much data an eSIM has used.

### Built-in payments (crypto, nothing to set up)

⚙️ Admin panel → 💳 Payments → 💵 Turn on built-in crypto. That is the whole setup: no account to open, no key to paste.

A customer taps 💳 Add balance, picks an amount, a coin and, where a coin has several, its network, and gets an address, the exact amount to send in that coin and 3 hours to send it. The coins are the ones NumberHub's API lists (`GET /topups/methods`): USDT and USDC on five networks, BTC, ETH, LTC, TRX, BNB, SOL, POL, DOGE, BCH, XMR, DAI and SHIB. Coins that need a memo next to the address are not offered. A few minutes after the network confirms, the money is added to **your NumberHub wallet** and the same amount to the customer's balance in your shop, and both of you get a message. So your customers' payments are the money your shop buys numbers with: you do not have to fund the wallet yourself first. What you earn on each number stays in your NumberHub wallet.

How it stays safe:

- Every customer gets an address of their own, opened for that one payment. Two customers who ask for the same amount never share one.
- The customer is credited exactly what reached your wallet. With USDT and USDC a short payment is credited as what arrived, never as the amount that was asked; every other coin has to arrive in full to be credited at all, because its dollar value cannot be checked transfer by transfer.
- A payment is credited once, even when the background check and the customer's 🔄 I've paid: check button race.
- A customer can have 3 addresses open and open 10 a day; a shop can open 300 a day. A shop that is paused, suspended or disconnected takes no payments.
- Money sent on another network, or after the 3 hours, cannot be recovered. The customer is told so on the payment screen. A payment that was sent in time and confirmed late is still added: a payment that was given up is looked at again for 3 days.
- Your customers' money is what your shop buys their numbers with. If your NumberHub wallet falls below what your customers paid in and have not spent yet, the shop stops giving out payment addresses and tells you, until the wallet covers it again.
- On a shop hosted by NumberHub, what your customers paid in and still hold is kept for the shop in your NumberHub wallet: it buys their numbers and cannot be spent on anything else. As they spend it, what you earned becomes yours to use. The platform reports those figures to the wallet service (`GET /internal/reserves` on the provisioning listener, same secret).
- What a customer paid in is theirs. In ⚙️ Admin you can take back only what you added by hand, never what they paid in; when they buy, their paid-in money is spent first.
- A balance you add by hand, approve as a manual deposit or take through your own gateway has no money behind it in your NumberHub wallet unless you put some there. It buys with your own money in the wallet, never with what other customers paid in: if your wallet holds only their money, that purchase waits ("sales are paused") and you are told to top up.
- On a platform run for others (`PROVISION_SECRET` set), built-in payments need the API key the operator's wallet service handed over. A shop running on a key its owner pasted in the builder bot does not offer them.
- Turning it off stops new addresses at once. An address a customer already has still works until it runs out, and a payment to it is still added.

You can use it together with your own gateway and with manual deposits; the customer then picks how to pay. An operator can make it the default for shops whose owner has not chosen (`NUMBERHUB_PAY_DEFAULT`).

### Automatic payments with your own account (crypto)

Connect your own payment account and customers top up without waiting for you. ⚙️ Admin panel → 💳 Payments:

- **🔑 Connect 🪙 OxaPay**: sign up at oxapay.com, create a merchant API key (Merchant Service) and send it to your bot. Customers pay in BTC, ETH, USDT and many more coins; the gateway fee is added to what they pay, so you receive the full amount.
- **🔑 Connect 🤖 @CryptoBot**: in @CryptoBot open Crypto Pay → Create App, copy the API token and send it to your bot. Customers pay inside Telegram with USDT, TON, BTC and more.

- **🔑 Connect 🇮🇩 KaseraPay (QRIS)**, for customers in Indonesia: sign up at pay.kasera.id, verify your account, create an API key under Developer and send it to your bot. Balances are in dollars and QRIS is paid in rupiah: dollars turn into rupiah at **today's rate by itself** (read from two public sources a few times a day; nothing about your customers is sent), so there is nothing to type. Under 💱 Rupiah for $1 you can add a percent on top, for example to cover the gateway's fee, or set a fixed rate of your own. One QRIS payment is Rp 5.000 to Rp 1.000.000. Customers pick an amount in dollars (in a shop paid only by QRIS each button also shows its rupiah, and the screen says what $1 is in rupiah there) or **type the amount in rupiah**: `13.000`, `13,000`, `Rp 13.000`, `13000 IDR`, `13rb` and `13k` all mean Rp 13.000. The QR asks for exactly the rupiah typed, and the balance added is those rupiah at your rate, rounded down to the cent; both are shown before paying. They scan the QR with any Indonesian bank or wallet app. QRIS top-ups start at **$0.50** (and never under the gateway's Rp 5.000); one payment can be up to Rp 1,000,000. A test key (`kp_test_…`) lets you try it first: test payments are reported as working and add no balance.

The bot checks the key with the gateway before keeping it (OxaPay with a sandbox invoice, so nothing is charged), deletes your message at once and stores the key encrypted. Connect one or both; with both, the customer picks.

Then the customer taps 💳 Add balance, picks an amount (or types one; your minimum applies, the maximum is $1,000), and gets a payment link valid for 60 minutes. Crypto top-ups start at $1 and QRIS top-ups at $0.50; a shop that takes QRIS offers $0.50, $1 and $2 before the larger amounts, and a way to pay is only offered for an amount it can take. The screen names how your shop is paid and says amounts are in US dollars. A number written in thousands (`13,000`, `1.000.000`) is never read as a decimal. Under 📝 Note for customers you can add your own short text to this screen (plain text, up to 300 characters). When the gateway reports the payment as paid, their balance goes up by itself, within about 20 seconds, and both of you get a message. The customer can also tap 🔄 I've paid: check.

The money goes straight to your own OxaPay or @CryptoBot balance; this platform never holds it. A payment is credited exactly once, even when the background check and the customer's button race. A customer can have 3 unpaid links open and open 10 a day. A link that expires unpaid is closed, and it is still checked for 6 hours in case a payment confirms late. An underpayment you accept by hand in your OxaPay dashboard is not credited automatically: the bot tells you to add what really arrived with ➕ Add balance. Removing a key (🗑) stops new links at once.

### Deposits

Instead of customers sending you their ID, they can ask for balance in the bot. Turn it on in ⚙️ Admin panel → 💳 Payments → ✏️ Payment details: write how customers pay you (for example `bKash: 01XXXXXXXXX`, a Binance Pay ID or a USDT address). Then:

1. The customer taps 💳 Add balance, sees your payment details, pays you, and sends the amount and the transaction ID or a screenshot.
2. You get the request in your bot at once (#1, #2, ...), with the screenshot, and three buttons: ✅ Approve, ✏️ Other amount (credit what really arrived) and ❌ Reject.
3. The customer gets a message: approved with their new balance, or not approved with your support contact.

A request is credited exactly once, even if you tap twice or on two devices. With a payment gateway connected too, customers see both: the crypto amounts first and 📝 I paid another way for this. A customer has one request waiting at a time and at most 5 a day; you can set a minimum. Requests that wait are also listed under 💳 Payments. Send `-` as the payment details to turn deposits off.

### Custom prices

One commission for everything can make expensive numbers too dear for your customers. Under ⚙️ Admin panel → 🏷 Custom prices you can:

- give any app its own price for all countries, or for one country: a fixed price like `0.35`, or its own commission like `10%`;
- set a profit cap: the most you earn on one number (for example `0.20`), so a $2.00 number sells for $2.20 instead of $2.60 at 30%.

A bot can have up to 200 custom prices. The screen lists them 20 to a page, each with its own 🗑 button.

The most specific setting wins: the app in that country, then the app, then your commission (held to the cap). A fixed price never sells below NumberHub's price: if NumberHub's price goes above it, that number sells at NumberHub's price and you earn nothing on it, but you never pay for a customer's number. The screen shows NumberHub's current price for the app and country while you set it, and warns you when your price is below it.

### Alerts you may get

The shop bot messages you, at most once an hour per problem, when:

- your NumberHub balance is too low for a customer's purchase (top up at [numberhub.io](https://numberhub.io); sales continue as soon as there is money),
- your API key reached its daily spend limit,
- NumberHub rejected your API key (it was revoked or rotated). Send a new one with 🤖 My bots, then 🔑 New API key,
- the key is missing a permission, or only works from certain IP addresses,
- your account has as many open orders for one app and country as NumberHub allows (all your shops count together),
- your NumberHub wallet is low (see "A warning before your wallet runs out"),
- a proxy data package, an eSIM or a rented number ended up in your NumberHub account with no customer paying for it (their balance no longer covered it, or NumberHub gave no clear answer for 20 hours). The message says where to find it.

While any of these lasts, customers who try to buy are told that buying is paused for a moment, and nothing is held from them.

## Money rules

These rules are covered by `tests/run_tests.py`.

A purchase goes like this:

1. The bot looks up the current price and checks it against the price on the button the customer tapped. If the price went up, nothing is held and the confirm screen is shown again with the new price. A customer without enough balance is told so before any request reaches NumberHub.
2. The customer's price is held on their balance and the order row is created, in one transaction. Nothing is charged yet. A customer can run one purchase at a time, so a double tap buys one number.
3. The bot buys at NumberHub with `POST /numbers`, sending `max_price` (the route's highest price) and an `Idempotency-Key` that is unique to this order, including across databases (it carries the order's creation time).
4. If NumberHub's purchase handler says no (sold out, price changed, wallet empty), the hold goes back at once. Any other trouble keeps the hold: a lost reply, a 5xx, or an answer from the layers in front of the handler (429, 401/403, "still in progress") after a request may already have arrived. The bot retries with the same key, so NumberHub returns the first result instead of buying a second number. If the outcome is still unknown, the order stays `buying` and the sweep asks again every 30 seconds with the same key and a byte for byte identical body. It never touches an order a live purchase is still working on, and gives the hold back after 20 hours (NumberHub forgets keys after 24, and a later replay would be a new purchase).
5. If a purchase that was given up on turns out to exist, the customer's hold is taken again and the order reopens. If the customer no longer has the money, the number is cancelled at NumberHub so no code arrives that nobody pays for.
6. When the NumberHub order ends, the local order is settled exactly once: the hold is charged if a code arrived and released if not. The claim and the balance change happen in one transaction, so the sync loop, the sweep loop and a customer's cancel tap cannot settle the same order twice. Status updates only move forward, so a list fetched before a cancel can't reopen the cancelled order.

Other rules:

- Every change to a customer's balance is a single conditional update with an audit row (`member_tx`).
- A rented number is the one purchase whose hold is charged while the order still runs: at its first SMS, or as soon as NumberHub no longer offers a refund for it (NumberHub says until when on the rental itself; the bot does not guess it from a clock). A cancel is believed only when it is final: NumberHub's own answer to the customer's cancel, or a cancelled rental that is still cancelled a minute later. NumberHub marks a rental cancelled before it asks the number's source and puts it back when the source refuses, and a refund for a rental that kept running would be the owner's loss.
- A customer can have at most 10 open orders, and at most 3 for the same app and country (`MAX_OPEN_PER_MEMBER`, `MAX_OPEN_PER_ROUTE`).
- If NumberHub refuses a buy because the price is higher than the list said (`price_exceeded`), the bot remembers the real price for that route for 15 minutes. The customer sees the new price once, and the next tap buys.
- Cancelling goes to NumberHub first. The local hold is released only after NumberHub confirms the cancel. If a code arrived in the meantime, the customer is told and charged for the code.

## Install and run

You need Python 3.11 or 3.12 and git.

```bash
git clone https://github.com/numberhub-io/numberhub-reseller.git
cd numberhub-reseller
python -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# paste the printed key into .env as SECRET_KEY, then fill in the rest
python main.py
```

On start the log shows one `reseller bot N (@name) started` line per shop and `Run polling` for each bot.

### Settings

Every setting is an environment variable, or a line in `.env`.

| Variable | Default | Meaning |
|---|---|---|
| `SECRET_KEY` | (required) | Fernet key that encrypts every bot token and API key in the database. Back it up: without it the stored tokens and keys cannot be read |
| `BUILDER_BOT_TOKEN` | empty | Token of the platform's builder bot. Empty means no builder: existing shops run, nobody can create new ones |
| `ADMIN_IDS` | empty | Telegram IDs of platform operators, comma separated. They get `/platform`, `/disable` and `/enable` in the builder bot |
| `DB_URL` | `sqlite+aiosqlite:///./reseller.db` | Database. SQLite is the tested choice |
| `NUMBERHUB_API` | `https://api.numberhub.io/v1` | NumberHub API base URL |
| `NUMBERHUB_SITE` | `https://numberhub.io` | Shown to resellers in the builder's instructions |
| `NUMBERHUB_API_PER_SEC` / `NUMBERHUB_API_BURST` | `8` / `16` | Calls to the NumberHub API a second, for the whole process, after a burst. The API allows 10 a second per address with a burst of 20, and every shop on a platform shares one address. `0` = no pacing |
| `NUMBERHUB_KEY_PER_SEC` / `NUMBERHUB_KEY_BURST` | `5` / `6` | Calls a second for one shop's API key, after a burst. Each key is allowed 60 calls in any 10 seconds; this keeps a busy shop at 56 or fewer. `0` = no pacing |
| `PAYMENT_CHECKS_PER_SEC` | `4` | How many deposit checks start a second. They run in batches, so they are kept under the overall pace and a customer's purchase never waits behind them. `0` = no pacing |
| `DEFAULT_MARKUP_PCT` | `30` | The commission the builder marks as recommended (⭐) when a shop is created |
| `MAX_MARKUP_PCT` | `300` | Highest commission a reseller may set |
| `SYNC_INTERVAL_SEC` | `5` | How often open orders are synced with NumberHub |
| `MAX_OPEN_PER_MEMBER` | `10` | Open orders one customer may have |
| `MAX_OPEN_PER_ROUTE` | `3` | Open orders one customer may have for the same app and country |
| `PROVISION_SECRET` | empty | Turns on the hosted path's listener (32+ characters). The NumberHub backend sends the same value. Empty means off |
| `PROVISION_PORT` | `8097` | Port of that listener, always on `127.0.0.1` |
| `NUMBERHUB_PAY_DEFAULT` | `false` | Built-in USDT payments for shops whose owner has not chosen. `false`: each owner turns them on in Admin, Payments. `true`: on for every shop until its owner turns them off |

## Deploy on a Linux server

The steps below assume Ubuntu or Debian with systemd. The code lives in `/opt/numberhub-reseller` and belongs to your admin account; the service runs as a separate user called `reseller` that can read the code but write only its data directory, `/var/lib/numberhub-reseller`. The unit file and backup script are in `deploy/`.

```bash
sudo apt install -y python3-venv sqlite3 git
sudo adduser --system --group --home /var/lib/numberhub-reseller reseller
sudo mkdir /opt/numberhub-reseller && sudo chown "$USER": /opt/numberhub-reseller
git clone https://github.com/numberhub-io/numberhub-reseller.git /opt/numberhub-reseller
cd /opt/numberhub-reseller
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
# edit .env: SECRET_KEY, BUILDER_BOT_TOKEN, ADMIN_IDS, and
#   DB_URL=sqlite+aiosqlite:////var/lib/numberhub-reseller/reseller.db
sudo chown root:reseller .env && sudo chmod 640 .env
sudo cp deploy/numberhub-reseller.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now numberhub-reseller
journalctl -u numberhub-reseller -f        # live log
```

Run exactly one instance. Two processes polling the same bot tokens take updates from each other (Telegram answers with `TelegramConflictError`) and customers' taps get lost.

To update:

```bash
cd /opt/numberhub-reseller
git pull
.venv/bin/pip install -r requirements.txt
sudo systemctl restart numberhub-reseller
```

A restart is safe: on SIGTERM every bot stops taking new updates first, then purchases already in progress get up to 60 seconds, and only then are the connections closed. Anything still unclear after that is finished by the sweep loop after the restart. The process then exits on its own, so systemd's `Restart=always` brings it back after a crash too.

The database schema is created on first start (`create_all`). There is no migration tool yet, so a release that adds a column to an existing table has to come with its own `ALTER TABLE` step.

Backups: `deploy/backup.sh` reads `DB_URL` from `.env`, makes a consistent copy with `sqlite3 .backup` while the bots run, and keeps 14 days in a `backups` folder next to the database. Run it from root's cron, for example `17 */6 * * * /opt/numberhub-reseller/deploy/backup.sh`, and copy the backups and `SECRET_KEY` to a second machine. A backup on the same disk does not survive the disk.

To restore a backup, stop the service first and remove the old WAL files, or SQLite may replay them over the restored copy:

```bash
sudo systemctl stop numberhub-reseller
cd /var/lib/numberhub-reseller
sudo rm -f reseller.db-wal reseller.db-shm
gunzip -c backups/reseller-20261002T061700Z.db.gz | sudo -u reseller tee reseller.db > /dev/null
sudo systemctl start numberhub-reseller
```

A restore takes balances and orders back to the moment of the backup. Purchases made after it are still on the resellers' NumberHub accounts; compare with their NumberHub order lists before adding any balance back by hand.

## Operating the platform

Operators listed in `ADMIN_IDS` have three commands in the builder bot:

| Command | What it does |
|---|---|
| `/platform` | Every shop with its number, owner, status, customers and 7 day sales |
| `/disable 12` | Stops new sales in shop number 12. Its customers are told it is paused and open orders still finish. The owner can't undo it (no resume, no new key, no broadcasts) |
| `/enable 12` | Lifts a `/disable`, and nothing else: the shop is as it was before. One its owner had paused stays paused, one waiting for a new API key or bot token still waits for it |

Useful log lines: `reseller N created by ...` (a new shop), `reseller N reconnected` (a new token for an existing bot), `bought order ...` (a sale), `order N settled: member X charged|refunded`, `recovered purchase` (an unclear purchase that the sweep finished), `given back` (a number nobody was holding money for, cancelled at NumberHub), and `sync failed for reseller N` (look at the traceback below it). A line at ERROR level always deserves a look.

## Tests

```bash
python -X utf8 tests/run_tests.py     # prints RESULT: N passed, M failed and exits 1 on failure
python -X utf8 tests/preview.py en    # prints every screen, text and buttons, in one language
```

`run_tests.py` runs the real code against `tests/fakes.py`: an in-memory NumberHub API with the same JSON shapes, idempotency rules and errors as the real one, and a fake Telegram session that records every message and button. It uses its own temporary database. CI runs it with pyflakes on Python 3.11 and 3.12 for every push (`.github/workflows/ci.yml`).

`tests/live_e2e.py` checks the whole path against the real NumberHub API with a real key, on a temporary database:

```bash
NH_KEY=nh_live_... python -X utf8 tests/live_e2e.py
```

It loads the catalog, buys the cheapest WhatsApp number in stock, checks the hold on both sides, replays the purchase with the same Idempotency-Key, waits for the cancel lock and cancels, then checks that both the customer's hold and the NumberHub wallet are back where they started. The wallet needs a little money (about $0.50), and nothing is charged unless an SMS happens to arrive in those 2 minutes.

## Project layout

| Path | What is in it |
|---|---|
| `main.py` | Starts the builder bot, every shop bot and the sync, sweep and warm loops; graceful shutdown |
| `app/runtime.py` | Starts and stops one shop bot (aiogram `Bot` and `Dispatcher`) and its NumberHub client |
| `app/provision.py` | The hosted path: a localhost listener NumberHub calls to create, reconnect, list, pause and resume shops |
| `app/selling.py` | Prices, buying (numbers, email codes, proxy data), cancelling, recovery of lost purchases, sync with NumberHub, settlement |
| `app/repo.py` | All database reads and writes, including the atomic balance updates |
| `app/models.py` | Tables: `resellers`, `members`, `member_tx`, `orders`, `price_rules`, `deposits`, `payments` |
| `app/payments.py` | Automatic top-ups: built-in USDT into the shop's NumberHub wallet, and the owner's own OxaPay or @CryptoBot |
| `app/fx.py` | Today's dollar-to-rupiah rate for QRIS payments: two public sources, kept in the database |
| `app/numberhub.py` | NumberHub API client (retries, idempotency, error mapping) |
| `app/bots/builder.py` | The builder bot: create a shop, my bots, operator commands |
| `app/bots/reseller.py` | The shop bot's customer screens |
| `app/bots/admin.py` | The shop owner's admin panel |
| `app/bots/callbacks.py` | Button payloads (Telegram allows 64 bytes) |
| `app/catalog_ui.py` | Popular apps, icons, clean app names, the A to Z grouping |
| `app/texts.py` | Order card, code message, owner alerts |
| `app/i18n.py`, `app/locales/` | The 14 customer languages (missing keys fall back to English) |
| `app/crypto.py` | Fernet encryption of stored secrets |
| `deploy/` | systemd unit and backup script |
| `tests/` | Offline suite, fakes, screen preview, live check |

## Troubleshooting

The bot does not answer at all. Check `journalctl -u numberhub-reseller` for `stopped with an error` (the bot retries on its own, with backoff) or `Telegram rejected the token`. A revoked token stops that one shop until the owner sends the new token through ➕ Create my bot, which reconnects the same bot. If the log shows `TelegramConflictError`, a second copy of the process (or another program) is polling the same token. The shop watches its own polling: Telegram rejecting the token, or 5 conflicts within 10 minutes, marks it `token_invalid` (shown as needs reconnecting), stops its polling and, for a conflict, tells the owner in their bot why. Its open orders keep syncing, a restart does not poll it, and sending the token again reconnects it.

Customers keep seeing "price changed". The price on NumberHub moved between the list and the purchase. The bot shows the new price and the next tap buys; if it repeats for one route, the route's price is moving fast or is out of stock.

"Buying is paused" for every customer. Usually the reseller's NumberHub wallet is empty, the key hit its daily limit, or the key was revoked. The owner gets an alert in their own bot saying which.

A customer says they were charged without a code. A charge only happens when NumberHub reports the order as received or completed, or reports a code. In the database, `orders` holds each order's status and codes and `member_tx` has an audit row for every change to the customer's balance.

`SECRET_KEY` was lost. The stored bot tokens and API keys cannot be decrypted, and the log says so for each shop. Customer balances and orders are still in the database: each reseller sends their bot token again through ➕ Create my bot, then their API key, and the shop comes back as it was.
