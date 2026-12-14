import argparse
import json

from app import app
from services.assessment_bank import sync_assessment_question_bank


def main():
    parser = argparse.ArgumentParser(description='Sync certification assessment question bank JSON files into DB.')
    parser.add_argument('--bank-dir', default=None, help='Optional directory containing assessment JSON files.')
    args = parser.parse_args()

    with app.app_context():
        result = sync_assessment_question_bank(bank_dir=args.bank_dir)
        print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
