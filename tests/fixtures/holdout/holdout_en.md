# Software Requirements Specification: Expense Reporting Portal

## 1. Introduction

### 1.1 Purpose

This document specifies the requirements for the Expense Reporting Portal used by employees of the company to submit business expenses for reimbursement.

### 1.2 Definitions

- **Employee** — a staff member who submits expense reports.
- **Approver** — a line manager who approves or rejects expense reports.
- **Report** — an expense report containing one or more expense items.

## 2. Functional Requirements

- **REQ-01.** The system shall allow an Employee to create a Report with up to 50 expense items.
- **REQ-02.** The system shall allow an Employee to attach a receipt image in JPEG, PNG or PDF format with a maximum size of 10 MB per file.
- **REQ-03.** The system shall be easy to use for all employees.
- **REQ-04.** The system shall send a submitted Report to the Approver within 1 minute after submission.
- **REQ-05.** The Approver shall be able to approve and/or reject individual expense items.
- **REQ-06.** The system shall reimburse approved Reports via the SAP FI module using an RFC call to BAPI_ACC_DOCUMENT_POST.
- **REQ-07.** The daily meal allowance per Employee shall be TBD.
- **REQ-08.** The system shall reject expense items dated more than 90 days before the Report submission date.
- **REQ-09.** If a Report is rejected, the system shall notify the Employee by email within 5 minutes, including the rejection reason.
- **REQ-10.** An Approver shall be able to delegate approval rights to another Approver for a period of up to 30 days.

## 3. Non-Functional Requirements

- **REQ-11.** The system shall return search results within 2 seconds for 95% of queries with up to 200 concurrent users.
- **REQ-12.** The portal shall be available 99.5% of the time per calendar month, excluding scheduled maintenance windows announced 48 hours in advance.
- **REQ-13.** User sessions shall expire after 15 minutes of inactivity.
- **REQ-14.** Sessions shall remain active for at least 60 minutes so that Employees do not have to log in again.
- **REQ-15.** All data in transit shall be encrypted using TLS 1.2 or higher.
- **REQ-16.** The system shall export approved Reports to a CSV file.
- **REQ-17.** The system shall store Reports and attached receipts for 5 years after reimbursement.
