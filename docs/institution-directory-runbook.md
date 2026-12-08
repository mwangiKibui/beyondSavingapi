# Kenya institution directory

Update the directory in **Admin → Institutions**. A saved change updates the directory used by account, loan and Planner pickers without an application deploy.

## Official sources

| Directory type | What to check | Official source |
| --- | --- | --- |
| Bank | The current commercial bank register. Check the legal entity behind each display name. | [CBK licensed institutions](https://centralbank.go.ke/licensed_institution/) |
| Mobile money | The authorized payment service provider and whether its approved services cover the mobile wallet. Keep the wallet name users recognize. | [CBK licensed institutions, Payment Service Providers](https://centralbank.go.ke/licensed_institution/) |
| SACCO | Both deposit-taking and authorized non-withdrawable deposit-taking lists. Check restrictions and any notices affecting the SACCO. | [SASRA regulated SACCOs](https://www.sasra.go.ke/regulated-saccos/) |
| Money market | The specific money market fund under its approved collective investment scheme. Check the fund name and currency where they distinguish products. | [CMA approved collective investment schemes](https://licensees.cma.or.ke/licenses/15/) |
| Insurer | The current licensed insurers list. Check the insurer entry and its approved class when relevant. | [IRA licensed entities](https://ira.go.ke/entities-registry/) |
| Pension | Registered schemes for pension products. Check the relevant licensed service-provider register when the directory entry is a provider. | [RBA registered schemes](https://www.rba.go.ke/downloads/registered-schemes/), [RBA service-provider publications](https://www.rba.go.ke/downloads/) |
| Government securities | CBK's DhowCSD information for Treasury bills and bonds. Check the instrument and issuer shown in the current CBK publication. | [CBK DhowCSD](https://centralbank.go.ke/cbk-dhowcsd/) |
| Digital lender | The provider in the CBK digital credit directory. Verify any app brand against the licensed legal entity before adding it. | [CBK digital credit providers](https://centralbank.go.ke/licensed_institution/digital-credit-providers/) |

## Refresh the directory

1. Review each source annually in the first quarter and use the latest list available. If a current-year list is pending, record the edition checked and revisit that type after publication. Review an affected entry sooner when a regulator publishes a license, restriction or revocation notice.
2. Compare the official list with **Admin → Institutions**, including the **Retired** filter. Use the admin unlisted-names endpoint to prioritize checks. Confirm each suggested name against the relevant official source before adding it. Leave unverified names and private lenders out of the public directory.
3. Use **Add institution** for individual entries. For a larger batch of banks, mobile money providers, SACCOs or money market funds, choose **Import CSV**, upload UTF-8 with the headers `name,account_type,regulator`, and review the preview before importing. Use individual additions for the other types.
4. Edit the existing record for a verified rename, or restore a retired record when the regulator confirms it is eligible again. Retire entries after confirming that they are no longer eligible. If the app blocks a rename because it reads that provider's statements, use the statement-provider onboarding workflow to coordinate the change. Turn on statement uploads only for a supported reader. [Provider onboarding runbook](provider-onboarding-runbook.md)
5. Spot-check changed entries in the relevant picker and confirm retired entries are still in the admin table. Record the review date, source links and editions, changes made and items awaiting follow-up in the refresh ticket.

## Review unlisted names

Call `GET /admin/institutions/unlisted?page=1&page_size=10` with an admin session. Each result has a display name and a count of distinct users across free-text lender names in Loans and Overdrafts and free-text institution names on Planner entries. Repeated entries by the same user count once. Case and spacing variants are grouped, and names already in the applicable directory, including retired entries, are excluded. Results are ordered by count and then by normalized name. The count helps prioritize verification.
