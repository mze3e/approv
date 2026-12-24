# Getting started

## Run

With Docker:

```bash
git clone https://github.com/mze3e/approv && cd approv
docker build -t approv .
docker run -p 127.0.0.1:8501:8501 -v approv-data:/data approv
```

Or with Python 3.11 or newer:

```bash
git clone https://github.com/mze3e/approv && cd approv
python -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install .
approv start
```

Then open http://localhost:8501.

The page is plain HTTP. Both commands above keep it on this computer. To let
others reach it, put a proxy that provides HTTPS in front.

## Set up and try it

1. The first screen asks for the **setup code** printed in the terminal (or in
   `docker logs`), your organisation's name, and an administrator password.
   Optionally give a place to copy the data to, such as `s3://my-bucket/approv`.
2. Sign in. Five workflows are ready: purchase, leave, expense, supplier
   onboarding and IT access. On **User Admin**, create a user with the `APPROVER` role and, for
   large amounts, one with the `FINANCE` role.
3. On the home page, start **Purchase request**, fill in the item and amount,
   and press **Submit**.
4. Sign in as the approver, open the request from **Pending Items** and press
   **Approve**. Requests over 1000 then wait for Finance.

The audit trail under the form shows who did what and when.

To try sample users instead (`admin`, `requester`, `manager`, `finance`, `hr`,
`legal`, `security`, `it`, `director`), start with `APPROV_SEED_DEMO=1` on empty data. Each password is the username. Never use this on a server others can
reach.
