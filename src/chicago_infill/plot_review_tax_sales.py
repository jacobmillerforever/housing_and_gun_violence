"""Dated tax-sale observations, separate from payment status and human labels."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re


def sha256(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def pin14(value):
    pin = re.sub(r'\D', '', str(value))
    if len(pin) != 14:
        raise ValueError(f'Invalid tax-sale PIN: {value}')
    return pin


def annual_event(record, calendar):
    raw = record['raw']
    year = int(raw.get('tax_sale_year', raw.get('taxyear')))
    # The 2010 result lists also contain older tax debts sold in that same auction.
    series_year = 2010 if record['dataset'] in {'sold_2010','forfeit_2010'} else year
    timing = calendar[str(series_year)]
    if record['dataset']=='sold_2010':
        result = 'Sold'
    elif record['dataset']=='forfeit_2010':
        result = 'Forfeited (not sold)'
    elif raw.get('sold_at_sale') is True:
        result = 'Sold'
    elif raw.get('sold_at_sale') is False:
        result = 'Offered; not sold'
    else:
        result = 'Outcome not supplied'
    pin = pin14(raw['pin'])
    return dict(kind='annual', pin14=pin, pin10=pin[:10], tax_year=year, sale_series_tax_year=series_year,
        sale_year=timing['sale_year'], sale_month=timing['month'], date_precision='month',
        date_source=timing['source'], result=result, buyer=raw.get('buyer_name'),
        taxes_offered=raw.get('tax_amount_offered'), amount_paid_by_buyer=raw.get('total_amount_paid'),
        bid_amount=None, years_owed=None, redemption_date=None, deed_date=None,
        source=record)


def scavenger_event(record):
    raw = record['raw']; pin = pin14(raw['PIN'])
    return dict(kind='scavenger', pin14=pin, pin10=pin[:10], tax_year=None,
        sale_year=int(raw['Sale Year']), sale_month=None, date_precision='year',
        date_source=record['source_url'], result=raw.get('Sale Result') or 'Outcome not supplied',
        buyer=raw.get('Buyer Name'), bid_amount=raw.get('Bid Amount'),
        taxes_offered=raw.get('Tax Offered'), amount_paid_by_buyer=None,
        years_owed=raw.get('Number of years owed'),
        redemption_date=raw.get('Date of Redemption Resulting from Sale'),
        deed_date=raw.get('Date of Deed Resulting from Sale'), source=record)


def evidence_for_year(year, events, annual_years, scavenger_years):
    def group(kind, available):
        found = [e for e in events if e['kind']==kind and e['sale_year']==year]
        return dict(status='matched' if found else 'no_match_in_loaded_source' if year in available else 'year_not_loaded',
                    events=found)
    outcomes = []
    for event in events:
        for field, label in [('redemption_date','Redemption reported'),('deed_date','Deed reported')]:
            date = event.get(field)
            if date and int(date[:4])==year:
                outcomes.append(dict(date=date[:10], event=label, sale=event))
    return dict(year=year, annual=group('annual',annual_years),
        scavenger=group('scavenger',scavenger_years),
        annual_tax_year_references=[e for e in events if e['kind']=='annual' and e['tax_year']==year],
        subsequent_outcomes=sorted(outcomes, key=lambda r:(r['date'],r['sale']['pin14'])))


class TaxSaleSupplement:
    def __init__(self, directory, bundle_directory):
        self.directory = Path(directory)
        manifest = self.directory/'manifest.json'
        self.metadata = json.loads(manifest.read_text(encoding='utf-8'))
        self.manifest_sha256 = sha256(manifest)
        if self.metadata['base_bundle_sha256'] != sha256(Path(bundle_directory)/'bundle.json'):
            raise ValueError('Tax-sale context belongs to a different review bundle')

    def apply(self, evidence):
        identity = evidence['plot']['plot_id']
        expected = self.metadata['plot_hashes'].get(identity)
        if expected is None:
            return evidence
        path = self.directory/'plots'/f'{identity}.json'
        if sha256(path) != expected:
            raise ValueError('Saved tax-sale context changed')
        tax_sales = json.loads(path.read_text(encoding='utf-8'))
        result = {**evidence, 'years':[{**row,'tax_sales':{
            **tax_sales['years'][str(row['year'])], 'supplement_sha256':self.manifest_sha256}}
            for row in evidence['years']], 'tax_sale_history':tax_sales['events']}
        result['source_versions'] = {**evidence.get('source_versions', {}),
            'review_tax_sales':[dict(manifest=str(self.directory/'manifest.json'),
                sha256=self.manifest_sha256, policy=self.metadata['policy'])]}
        return result
