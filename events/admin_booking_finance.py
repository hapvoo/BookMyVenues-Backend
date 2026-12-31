"""Financial reporting for the super admin's per-event bookings popup."""
from reports.common import tickets_text
from reports.finance import order_money
from reports.workbook import Cell, Sheet, build, col, xlsx_response

CURRENCY = '"₹"#,##0.00'


def event_finances(orders):
    summary = dict(totalOrders=len(orders), ticketsSold=0, vendorPayable=0,
                   feeEarnings=0, totalCollected=0, refunds=0, ticketRevenue=0)
    sources = {name: dict(orders=0, collected=0) for name in ('Online', 'Walk-in')}
    details = {}
    # All orders remain visible. If two reference one capture, prefer the
    # refund record so a duplicate confirmed row cannot hide money returned.
    payment_owners = {}
    for order in orders:
        if order.razorpay_payment_id and order_money(order).online:
            payment = order.razorpay_payment_id
            if payment not in payment_owners or order.status == 'refunded':
                payment_owners[payment] = order.pk

    for order in orders:
        money = order_money(order)
        duplicate = bool(money.online and payment_owners[order.razorpay_payment_id] != order.pk)
        source = 'Walk-in' if order.cash_collected else 'Online'
        paid = 0 if duplicate else money.received
        refunded = 0 if duplicate else money.refunded
        # Event settlement recognizes confirmed sales, including free orders
        # with a platform-funded discount. Returned tickets are not payable.
        kept = order.status == 'confirmed' and not duplicate and (paid or order.amount == 0)
        payable = order.vendor_revenue if kept else 0
        summary['ticketRevenue'] += order.subtotal if kept else 0
        summary['ticketsSold'] += order.ticket_count if kept else 0
        summary['vendorPayable'] += payable
        summary['feeEarnings'] += order.fee if kept else 0
        summary['totalCollected'] += paid - refunded
        summary['refunds'] += refunded
        sources[source]['orders'] += 1
        sources[source]['collected'] += paid - refunded
        details[order.pk] = (source, paid, refunded, payable, duplicate)
    summary['sources'] = sources
    return summary, details


def event_workbook(event, orders, summary, details):
    def amount(value):
        return Cell(value, CURRENCY)

    metrics = [
        ['Event', event.name], ['Total orders', summary['totalOrders']],
        ['Tickets sold', summary['ticketsSold']],
        ['Vendor payable', amount(summary['vendorPayable'])],
        ['HAPVOO convenience fee earnings', amount(summary['feeEarnings'])],
        ['Refunds issued', amount(summary['refunds'])],
        ['Total collected (after refunds)', amount(summary['totalCollected'])],
    ]
    for source, values in summary['sources'].items():
        metrics.extend([[f'{source} orders', values['orders']],
                        [f'{source} collected (after refunds)', amount(values['collected'])]])

    columns = [
        col('Order ID', 22), col('Customer name', 25), col('Mobile number', 18),
        col('Ticket category', 40), col('Quantity', 12), col('Booking source', 18),
        col('Ticket amount before discount', 30, CURRENCY), col('Discount', 16, CURRENCY),
        col('Convenience fee', 20, CURRENCY), col('Total paid', 16, CURRENCY),
        col('Refunds issued', 18, CURRENCY), col('Vendor payable', 18, CURRENCY),
        col('Payment status', 22), col('Order status', 22), col('Payment ID', 26), col('Duplicate payment', 20),
    ]

    def rows():
        for order in orders:
            source, paid, refunded, payable, duplicate = details[order.pk]
            discount = (order.offer or {}).get('discount', 0)
            yield [order.id, order.customer_name, order.phone, tickets_text(order.items),
                   order.ticket_count, source, order.subtotal + discount, discount,
                   order.fee, paid, refunded, payable, order.state_fields()['paymentStateLabel'], order.status,
                   order.razorpay_payment_id, duplicate]

    sheets = [Sheet('Financial Summary', [col('Metric', 38), col('Value', 32)], metrics, filters=False),
              Sheet('Detailed Bookings', columns, rows())]
    return xlsx_response(build(sheets), f'event_{event.pk}_bookings.xlsx')
