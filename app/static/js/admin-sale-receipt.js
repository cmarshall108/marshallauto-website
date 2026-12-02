(function () {
    'use strict';

    const form = document.getElementById('sale-receipt-form');
    const chargesRoot = document.getElementById('receipt-other-charges');
    const addChargeButton = document.getElementById('receipt-add-charge');
    const chargesField = document.getElementById('other_charges_data');
    const totalDisplay = document.getElementById('receipt-total');
    const otdField = document.getElementById('otd_price');
    const taxField = document.getElementById('receipt-sales-tax');
    const agreedField = document.getElementById('receipt-agreed-price');
    const feesField = document.getElementById('receipt-government-fees');
    if (!form || !chargesRoot || !addChargeButton || !chargesField || !totalDisplay) return;

    const money = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });

    function amountInCents(value) {
        const text = String(value || '').trim();
        if (!text) return 0;
        const match = text.match(/^(-?)(\d+)(?:\.(\d{1,2}))?$/);
        if (!match) {
            const amount = Number.parseFloat(text);
            return Number.isFinite(amount) ? Math.round(amount * 100) : 0;
        }
        const cents = Number(match[2]) * 100 + Number((match[3] || '').padEnd(2, '0'));
        return match[1] ? -cents : cents;
    }

    function formatCents(cents) {
        return money.format(cents / 100);
    }

    function addCharge(description = '', amount = '') {
        if (chargesRoot.children.length >= 20) return;
        const row = document.createElement('div');
        row.className = 'row g-2 align-items-center';
        const label = document.createElement('div');
        label.className = 'col-md-6';
        const descriptionField = document.createElement('input');
        descriptionField.type = 'text';
        descriptionField.maxLength = 128;
        descriptionField.required = true;
        descriptionField.className = 'form-control';
        descriptionField.placeholder = 'Charge description';
        descriptionField.setAttribute('aria-label', 'Other charge description');
        descriptionField.value = description;
        label.appendChild(descriptionField);

        const value = document.createElement('div');
        value.className = 'col-md-4';
        const amountField = document.createElement('input');
        amountField.type = 'number';
        amountField.min = '0';
        amountField.max = '99999999.99';
        amountField.step = '0.01';
        amountField.required = true;
        amountField.className = 'form-control receipt-other-amount';
        amountField.placeholder = 'Amount ($)';
        amountField.setAttribute('aria-label', 'Other charge amount in dollars');
        amountField.value = amount;
        value.appendChild(amountField);

        const remove = document.createElement('div');
        remove.className = 'col-md-2';
        const removeButton = document.createElement('button');
        removeButton.type = 'button';
        removeButton.className = 'btn btn-outline-danger w-100';
        removeButton.textContent = 'Remove';
        removeButton.addEventListener('click', () => {
            row.remove();
            updateTotal();
        });
        remove.appendChild(removeButton);
        row.append(label, value, remove);
        chargesRoot.appendChild(row);
        descriptionField.addEventListener('input', updateTotal);
        amountField.addEventListener('input', updateTotal);
        updateTotal();
    }

    function configuredFeeCents() {
        const title = Number(form.dataset.titleFeeCents);
        const plate = Number(form.dataset.plateFeeCents);
        return {
            title: Number.isFinite(title) ? title : 6675,
            plate: Number.isFinite(plate) ? plate : 4625,
        };
    }

    function splitOtd(otdCents) {
        const configured = configuredFeeCents();
        const flat = configured.title + configured.plate;
        if (otdCents < flat) {
            return { sale: otdCents, tax: 0, fees: 0 };
        }
        const taxable = otdCents - flat;
        const sale = Math.round(taxable * 100 / 103);
        return { sale: sale, tax: taxable - sale, fees: flat };
    }

    function centsToValue(cents) {
        return (cents / 100).toFixed(2);
    }

    function fillSplitFields(otdCents) {
        const split = splitOtd(otdCents);
        if (taxField) taxField.value = centsToValue(split.tax);
        if (agreedField) agreedField.value = centsToValue(split.sale);
        if (feesField) feesField.value = centsToValue(split.fees);
    }

    function syncOtdFromSplitFields() {
        if (!otdField) return;
        const total = [agreedField, taxField, feesField].reduce(
            (sum, field) => sum + Math.max(0, amountInCents(field && field.value)), 0,
        );
        otdField.value = centsToValue(total);
    }

    function updateTotal() {
        const otdCents = Math.max(0, amountInCents(otdField && otdField.value));
        let cents = otdCents;
        form.querySelectorAll('.receipt-amount').forEach((field) => {
            cents += amountInCents(field.value);
        });
        chargesRoot.querySelectorAll('.receipt-other-amount').forEach((field) => {
            cents += amountInCents(field.value);
        });
        form.querySelectorAll('.receipt-credit').forEach((field) => {
            cents -= amountInCents(field.value);
        });
        cents = Math.max(0, cents);
        totalDisplay.textContent = formatCents(cents);
    }

    try {
        const existing = JSON.parse(window.initialSaleReceiptCharges || '[]');
        if (Array.isArray(existing)) {
            existing.slice(0, 20).forEach((charge) => {
                if (charge && typeof charge === 'object') {
                    addCharge(charge.description || '', charge.amount || '');
                }
            });
        }
    } catch (error) {
        chargesField.value = '[]';
    }

    addChargeButton.addEventListener('click', () => addCharge());
    form.querySelectorAll('.receipt-amount, .receipt-credit').forEach((field) => {
        field.addEventListener('input', updateTotal);
    });
    if (otdField) {
        otdField.addEventListener('input', () => {
            fillSplitFields(Math.max(0, amountInCents(otdField.value)));
            updateTotal();
        });
    }
    [agreedField, taxField, feesField].forEach((field) => {
        if (!field) return;
        field.addEventListener('input', () => {
            syncOtdFromSplitFields();
            updateTotal();
        });
    });
    form.addEventListener('submit', () => {
        const charges = Array.from(chargesRoot.children).map((row) => ({
            description: row.querySelector('input[type="text"]').value.trim(),
            amount: row.querySelector('input[type="number"]').value,
        }));
        chargesField.value = JSON.stringify(charges);
    });
    updateTotal();
})();
