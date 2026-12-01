-- Nightly operations code that works on-premises but hits cloud service limits.
CREATE OR ALTER PROCEDURE dbo.usp_NightlyExport
    @BusinessDate date
AS
BEGIN
    SET NOCOUNT ON;
    -- copy the day's postings to the reporting database on the same server
    INSERT INTO Reporting.dbo.DailyPostings (AccountId, Amount, ValueDate)
    SELECT AccountId, Amount, ValueDate FROM dbo.Transactions WHERE ValueDate = @BusinessDate;

    -- write the regulatory extract to a file share
    EXEC master.dbo.xp_cmdshell 'bcp "SELECT * FROM CoreBanking.dbo.Transactions" queryout \\fileshare\extracts\txn.csv -c -T';

    EXEC msdb.dbo.sp_send_dbmail @profile_name = 'ops', @recipients = 'ops-team@example.com',
         @subject = 'Nightly export finished', @body = 'Extract written';
END
GO

CREATE OR ALTER PROCEDURE dbo.usp_ScheduleEndOfDay
AS
BEGIN
    EXEC msdb.dbo.sp_add_job @job_name = N'EndOfDay';
    EXEC msdb.dbo.sp_add_jobstep @job_name = N'EndOfDay', @step_name = N'run',
         @command = N'EXEC CoreBanking.dbo.usp_EndOfDay @BusinessDate = NULL';
END
GO

CREATE OR ALTER PROCEDURE dbo.usp_FxRatesFromTreasury
AS
BEGIN
    SELECT CurrencyCode, MidRate
    FROM OPENQUERY(TREASURY_LINK, 'SELECT ccy AS CurrencyCode, mid AS MidRate FROM fx.rates');
END
GO
